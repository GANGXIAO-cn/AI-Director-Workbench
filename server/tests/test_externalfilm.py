"""V2.7 local film workflow. Real MP4 decode, API requests, delivery and ZIP verification."""
from io import BytesIO
import json
import subprocess
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from helpers import Env
from test_continuous_wake import run_record
from workbench import cuthistory, externalfilm, filmauto, filmedit, videoplan
from workbench.app import create_app
from workbench.storage import sha256_bytes
from workbench.videoqueue import VideoQueue


def movie(color="red"):
    return subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=96x128:r=12:d=0.5",
        "-c:v", "libx264", "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"
    ])


def client_for(wb):
    return TestClient(create_app(wb, inline_worker=True, token="offline"), headers={"x-adw-token": "offline"})


def upload(client, eid, publish, video):
    return client.post("/api/social/films/"+eid, data={"publish":publish}, files={"file":("test.mp4", video, "video/mp4")})


def meet_product_requirements(env, eid):
    # PUGGY ROOM has a real delivery gate, independent of uploading a movie.
    wb = env.wb
    master = wb.use_project_product(eid, "02", "fixture-mug")["versionId"]
    wb.save_product_placement(eid, "02", "S01", "马克杯放在窗台，正面朝向镜头", master, "", "fixture-placement")
    wb.mark_image(eid, master, "required", ["S01"], command_id="fixture-required")
    prompts = wb._continuous_version(env.art(eid, "prompts")["adopted_version_id"])
    first = prompts["segments"]["G01"]
    first["refs"].append(dict(assetVersionId=master,label="图片2",kind="image",role="马克杯",shots=["S01"]))
    first["txt"] += " 图片2 中的马克杯放在窗台。"
    version, _ = env.save_adopt(eid, "prompts", prompts, "fixture-product-prompts")
    env.review_segments(version, list(prompts["segments"]))
    saved = wb._continuous_version(env.art(eid, "publish")["adopted_version_id"])
    env.save_adopt(eid, "publish", saved, "fixture-ready-copy")
    assert not wb.delivery_problems(eid, "full")[0], wb.delivery_problems(eid, "full")[0]


def calls(env):
    return {k:len(v.calls) for k,v in env.wb.executors.items()}


@pytest.mark.parametrize("expert", [False, True])
def test_stop_without_generation_and_download_seven_segments(tmp_path, monkeypatch, expert):
    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(deliver=False, spec_overrides={"skipVideoGeneration":True})
    eid = case["eid"]
    before = calls(env)
    assert wb.episode_view(eid)["filmStart"] is None
    # Manual adoption already performs the ordinary 11 check when complete.
    assert wb.episode_view(eid)["productionStatus"]["delivery"]
    if expert:
        wb.set_cooperation_mode(eid, "expert", "advanced")
        cid = run_record(env, eid)
        assert wb._continuous_delivery(cid)
        with env.db() as db:
            result = db.execute("SELECT state,reason,cursor FROM continuous_run WHERE id=?", (cid,)).fetchone()
            assert result["state"] == "done" and "不生成视频" in result["reason"]
            did = json.loads(result["cursor"])["deliveryId"]
            db.execute("UPDATE continuous_run SET cursor=json_set(cursor,'$.roleProtocol',1) WHERE id=?", (cid,))
    else:
        did = wb.deliver(eid, "full", "text-only")["deliveryId"]
    assert wb.deliver(eid, "full", "repack")["deliveryId"] == did
    client = client_for(wb)
    q = VideoQueue(wb.store.root)
    def unexpected(*args, **kwargs):
        pytest.fail("Unrequested production dispatch")
    monkeypatch.setattr(videoplan, "plan", unexpected)
    monkeypatch.setattr(filmedit, "_advance_delivery", unexpected)
    monkeypatch.setattr(q, "enqueue_batch", unexpected)
    for _ in range(2):
        filmauto.recover_existing(wb)
        assert filmauto.resume_delivery(wb, did, manual_retry=True, authorize_unknown=True)["state"] == "不生成视频"
        filmauto.advance(wb, q)
        filmedit.advance(wb, q)
        view = wb.episode_view(eid)
        assert view["filmStart"] is None
        assert view["productionStatus"]["delivery"] and not view["productionStatus"]["finecut"]
        package = client.get("/api/social/text-delivery/"+did)
        assert package.status_code == 200, package.text[:200]
        with ZipFile(BytesIO(package.content)) as z:
            manifest = json.loads(z.read("manifest.json"))
            assert set(z.namelist()) == {"manifest.json", *manifest["files"]}
            assert all(sha256_bytes(z.read(k)) == v for k,v in manifest["files"].items())
            episode = json.loads(z.read("episode.json"))
            assert len(episode["segments"]) == 7
            assets = {a["id"]:a["path"] for a in episode["assets"]}
            for seg in episode["segments"]:
                assert z.read(seg["prompt"])
                assert seg["references"]
                assert all(z.read(assets[r["asset_id"]]) for r in seg["references"])
            assert z.read("00_图文对照.html") and z.read("01_发布包.md") and z.read("03_精剪交接.md")
    assert client.post(f"/api/video/{did}/plan").status_code == 422
    card = wb.project_episode_page(case["pid"])["episodes"][0]
    assert "不生成视频" in card["label"] and not card["filmCompleted"]
    with env.db() as db, q.db() as video:
        assert not db.execute("SELECT 1 FROM film_start").fetchone()
        assert not video.execute("SELECT 1 FROM job").fetchone()
        assert not video.execute("SELECT 1 FROM soundtrack").fetchone()
    assert calls(env) == before


@pytest.mark.parametrize("skip", [False, True])
def test_upload_before_delivery_history_and_bound_copy(tmp_path, monkeypatch, skip):
    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(config="puggy", deliver=False, spec_overrides={"skipVideoGeneration":skip})
    pid,eid = case["pid"],case["eid"]
    art = env.art(eid, "publish")
    publish = art["adopted_version_id"]
    title = wb.compose_publish(eid, publish)["unifiedPlatforms"]["youtube"]["title"]
    client = client_for(wb)
    path = "/api/social/films/"+eid
    a,b = movie(),movie("green")
    before = calls(env)
    with env.db() as db:
        start = [tuple(r) for r in db.execute("SELECT * FROM film_start")]
    first = upload(client,eid,publish,a)
    assert first.status_code == 200, first.text
    key = first.json()["selected"]
    assert upload(client,eid,publish,a).json()["selected"] == key
    assert client.get(path+"/"+key).content == a
    assert client.get("/api/social/enabled/director/"+eid).json()["enabled"]
    assert not wb.episode_view(eid)["productionStatus"]["delivery"]
    assert wb.episode_view(eid)["productionStatus"]["finecut"]
    assert wb.project_episode_page(pid, status="finished")["episodes"][0]["label"] == "已成片 · 导演手动上传"
    for invalid in [b"", b"broken", a[:len(a)//2]]:
        assert upload(client,eid,publish,invalid).status_code == 422
        assert client.get(path).json()["selected"] == key
    cover = BytesIO()
    Image.new("RGB",(12,18)).save(cover,"PNG")
    def package(ident, expected, expected_title):
        result = client.post("/api/social/export",data=dict(mode="director",key=eid,selected=ident,bindProject=pid),
                             files={"cover":("cover.png",cover.getvalue(),"image/png")})
        assert result.status_code==200, result.text
        info = result.json()["manifest"]
        assert info["schema_version"]=="1.0"
        assert info["platforms"]["youtube"]["title"] == expected_title
        raw = client.get("/api/social/download/"+info["delivery_uid"]).content
        with ZipFile(BytesIO(raw)) as z:
            assert z.read("movie.mp4")==expected and z.read(info["covers"]["common"])==cover.getvalue()
            assert json.loads(z.read("manifest.json"))==info
    package(key,a,title)
    assert calls(env)==before
    with env.db() as db:
        assert [tuple(r) for r in db.execute("SELECT * FROM film_start")]==start
        assert not db.execute("SELECT 1 FROM delivery").fetchone()
    new_content = dict(art["versions"][-1]["content"], title="Changed Night Shift")
    new_pub, _ = env.save_adopt(eid,"publish",new_content,"new-copy")
    new_title = wb.compose_publish(eid,new_pub)["unifiedPlatforms"]["youtube"]["title"]
    assert new_title != title
    assert upload(client,eid,publish,b).status_code==409
    later = upload(client,eid,new_pub,b).json()
    assert len(later["items"])==2
    package(later["selected"],b,new_title)
    assert client.post(path+"/select",json={"id":key}).json()["selected"]==key
    package(key,a,title)
    meet_product_requirements(env, eid)
    did = wb.deliver(eid,"full","after-upload")["deliveryId"]
    assert client.get("/api/social/text-delivery/"+did).status_code==200
    folder = wb.store.root / "video-production" / did / "finecut"
    folder.mkdir(parents=True, exist_ok=True)
    auto = folder/"final.mp4"
    auto.write_bytes(movie("blue"))
    cuthistory.save(folder,auto,"已交片")
    history = client.get(path).json()
    assert history["selected"]==key and len(history["items"])==3
    automatic = next(item for item in history["items"] if not item["manual"])
    assert client.post(path+"/select",json={"id":automatic["id"]}).json()["selected"]==automatic["id"]
    assert not wb.episode_view(eid)["directorChoice"]["manual"]
    assert client.post(path+"/select",json={"id":key}).json()["selected"]==key
    restarted = Env(tmp_path)
    assert restarted.wb.episode_view(eid)["directorChoice"]["id"]==key
    assert restarted.wb.episode_view(eid)["directorChoice"]["publish"]==publish
    if skip:
        from workbench.service import Workbench
        out = tmp_path / "portable"
        wb.export_project_folder(pid, str(out))
        portable = Workbench(out,{})
        assert portable.episode_view(eid)["directorChoice"]["available"]
        assert client_for(portable).get(path+"/"+key).content == a
        backup = wb.backup("director movie")
        restored = tmp_path / "restored"
        wb.restore(backup["backupId"], str(restored))
        assert client_for(Workbench(restored,{})).get(path+"/"+key).content == a


def test_upload_requires_adoption_and_rechecks_after_decode(tmp_path, monkeypatch):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    wb = env.wb
    client = client_for(wb)
    assert upload(client,eid,"missing",b"no video").status_code==422
    case = env.full_episode(code="E02",deliver=False)
    eid = case["eid"]
    publish = env.art(eid,"publish")["adopted_version_id"]
    validate = externalfilm._duration
    def change(path):
        duration = validate(path)
        with env.db() as db:
            db.execute("UPDATE artifact SET adopted_version_id=NULL WHERE episode_id=? AND stage='publish'", (eid,))
        return duration
    monkeypatch.setattr(externalfilm,"_duration",change)
    assert upload(client,eid,publish,movie()).status_code in (409,422)
    assert not externalfilm.listing(wb,eid)["items"]
