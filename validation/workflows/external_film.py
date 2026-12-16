"""Run Playwright against a loopback-only, fake-provider store and verify both downloads."""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import zipfile

import uvicorn

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "server"), str(REPO / "server/tests")]
from helpers import Env
from workbench import app
from workbench.videoqueue import VideoQueue
from workbench.executors.fake import directed
from workbench import filmauto, filmedit


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def happywan_fixture(env):
    segments = dict(G01=[6000,6000],G02=[9000],G03=[7000,7000],
                    G04=[1000,1500,1500,1500,1500], G05=[1000,2000,2000,2000], G06=[2000,2000,2000,3000],
                    G07=[8000],G08=[6000],G09=[8000])
    case = env.full_episode(code="E05", segments=segments, through_plan=True,
                            spec_overrides=dict(videoProfileId="happywan", videoChannel="fal", skipVideoGeneration=True))
    eid, wb = case["eid"], env.wb
    for n, shot in enumerate((6,7,9,11,12,13,15,16,18)):
        image = env.image(case["pid"], eid, name=f"参考图{n+1}", category="scene", rgb=(10,30+n,50))["versionId"]
        wb.mark_image(eid,image,"required",[f"S{shot:02d}"],command_id=f"fixture-ref-{n}")
    wb.mark_image(eid, case["img"]["versionId"], "required", [f"S{i:02d}" for i in (1,3,4,19,20,21)], command_id="fixture-identity")
    return finish_happywan_fixture(env,eid)


def finish_happywan_fixture(env,eid):
    wb=env.wb
    from helpers import saved_video_groups
    saved_video_groups(env,eid,[["G01"], ["G02"], ["G03"], ["G04","G05","G06"], ["G07"], ["G08"], ["G09"]])
    env.codex.script = [lambda request:directed(request, "codex")]*8
    task = wb.create_task(eid, "prompts", "按段整理", prompt_images=False, executor={"create":{"provider":"codex"}})
    env.drain(task["runId"])
    art = env.art(eid, "prompts")
    wb.adopt(art["id"], art["versions"][-1]["id"], None, "e05-prompts", and_continue=True)
    env.save_adopt(eid, "publish", dict(title="First Night Shift",body="Afu takes his first night shift.",
        tags=["shiba"],suno_title="Night Shift",suno_style="lofi, quiet, 90 BPM",suno_exclude="vocals",
        cues=[dict(at="00:10.000",action="压低")]))
    return eid


def main():
    root = Path(os.environ.get("ADW_EXTERNAL_TEST_DIR", "/private/tmp/adw-v27-external-smoke")).resolve()
    assert root.is_relative_to(Path("/private/tmp").resolve()) and root.name.endswith("external-smoke")
    root.mkdir(parents=True, exist_ok=True)
    env = Env(root)
    wb = env.wb
    with env.db() as db:
        existing = dict(db.execute("SELECT display_code,id FROM episode"))
    e1 = existing.get("E01") or env.full_episode(
        config="puggy", code="E01", deliver=False, spec_overrides={"skipVideoGeneration": True}
    )["eid"]
    e2 = existing.get("E02") or env.full_episode(
        code="E02", deliver=True, spec_overrides={"skipVideoGeneration": True}
    )["eid"]
    e3 = existing.get("E03") or env.new_episode(code="E03")[1]
    e5 = existing.get("E05") or happywan_fixture(env)
    did = wb.deliver(e5, "full", "e05-full")["deliveryId"]
    assert wb.verify_delivery(did)["ok"]
    assert len(wb.delivery_view(did)["segments"]) == 7
    assert not wb.episode_view(e1)["productionStatus"]["delivery"]
    assert wb.episode_view(e2)["productionStatus"]["delivery"]
    src = Path(os.environ.get("ADW_TEST_REPLAY", REPO/"output/E62-fal-HappyWan/01-03/480p/HappyWan.mp4"))
    for n, sec in enumerate(("0", "5")):
        out = root / f"replay-{n}.mp4"
        if not out.is_file():
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", sec, "-i", str(src), "-t", "1.25",
                            "-vf", "scale=240:-2", "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart",
                            "-n", str(out)], check=True)
    before = {k:len(v.calls) for k,v in wb.executors.items()}
    q = VideoQueue(wb.store.root)
    filmauto.recover_existing(wb)
    assert filmauto.resume_delivery(wb,did,manual_retry=True)["state"] == "不生成视频"
    filmauto.advance(wb,q)
    filmedit.advance(wb,q)
    if (root/"web/dist/index.html").is_file():
        app.REPO = root
    assert (app.REPO/"web/dist/index.html").is_file(), "Build web first"
    api = app.create_app(wb, inline_worker=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        srv = uvicorn.Server(uvicorn.Config(api, log_level="error"))
        thread = threading.Thread(target=srv.run, kwargs={"sockets":[listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if srv.started:
                    break
                time.sleep(0.05)
            assert srv.started
            subprocess.run(["node", str(Path(__file__).with_suffix(".cjs")), str(port), str(root), e1,e2,e3,e5,did],
                           check=True,timeout=120)
        finally:
            srv.should_exit = True
            thread.join(timeout=10)
    with zipfile.ZipFile(root/"text.zip") as package:
        base = root/"unpacked"
        files = json.loads(package.read("manifest.json"))["files"]
        assert set(package.namelist()) == {"manifest.json", *files}
        assert all(not Path(f).is_absolute() and ".." not in Path(f).parts for f in files)
        package.extractall(base)
        assert all(sha((base/f).read_bytes())==digest for f,digest in files.items())
        episode = json.loads((base/"episode.json").read_bytes())
        assert len(episode["segments"]) == 7
        assets = {v["id"]:v["path"] for v in episode["assets"]}
        for segment in episode["segments"]:
            assert (base/segment["prompt"]).read_text().strip()
            assert segment["references"] and all((base/assets[r["asset_id"]]).is_file() for r in segment["references"])
    with zipfile.ZipFile(root/"happywan.zip") as package:
        manifest = json.loads(package.read("episode.json"))
        assert len(manifest["segments"]) == 7
        fourth = manifest["segments"][3]
        assert fourth["duration_s"] == 23 and len(fourth["sources"]) == 3
        assert manifest["design_duration_s"] == 80
        assert [len(source["shots"]) for source in fourth["sources"]] == [5,4,4]
        assert len(fourth["references"]) == 9
        assert "23 s" in package.read(fourth["prompt"]).decode()
        assert all(sha(package.read(p)) == d for p,d in json.loads(package.read("manifest.json"))["files"].items())
    with zipfile.ZipFile(root/"publish.zip") as package:
        data = json.loads(package.read("manifest.json"))
        assert data["schema_version"]=="1.0" and data["platforms"]["youtube"]["title"]
        assert set(package.namelist())=={"manifest.json", "movie.mp4"}
        package.extractall(root/"publish")
        assert data["video"]["sha256"]==sha((root/"replay-0.mp4").read_bytes())==sha((root/"publish/movie.mp4").read_bytes())
    with env.db() as db, VideoQueue(wb.store.root).db() as queue:
        assert not db.execute("SELECT 1 FROM film_start").fetchone()
        trial = db.execute("SELECT id,segments FROM delivery WHERE episode_id=? AND scope='trial'", (e5,)).fetchall()
        assert len(trial)==1 and json.loads(trial[0]["segments"])==["G04"]
        assert wb.verify_delivery(trial[0]["id"])["ok"]
        trial_manifest = json.loads((wb.store.root/wb.delivery_view(trial[0]["id"])["relpath"]/"episode.json").read_bytes())
        assert trial_manifest["design_duration_s"]==23 and len(trial_manifest["segments"][0]["references"])==9
        assert not queue.execute("SELECT 1 FROM job").fetchone()
        assert not queue.execute("SELECT 1 FROM soundtrack").fetchone()
        assert db.execute("SELECT count(*) FROM director_movie WHERE episode_id=?", (e1,)).fetchone()[0]==2
    assert before == {k:len(v.calls) for k,v in wb.executors.items()}
    print(json.dumps(dict(textSegments=7, files=len(files), schema=data["schema_version"], selectedReplay=0,
                          movieVersions=2, happyWanSegments=7, fourthSeconds=23, totalSeconds=80, fourthShots=13, fourthReferences=9, newModelCalls=0, jobs=0, music=0, externalSubmissions=0)))


if __name__ == "__main__":
    main()
