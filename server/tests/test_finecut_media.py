"""Exercise publication, protected files, and the two real editing routes with synthetic media."""
import subprocess

import pytest

from helpers import Env
from workbench import audioremix, bundledfinecut, filmedit, finecutmedia as media, filmconversation
from workbench.storage import canonical, file_sha256, write_atomic
from workbench.videoqueue import VideoQueue


def test_release_owns_only_receipted_generation(tmp_path):
    folder = tmp_path/"delivery/finecut"
    folder.mkdir(parents=True)
    work = folder/media.WORK
    media.start(work)
    with media.track(work):
        for path in (work/"source.mp4", work/"master.wav"):
            with media.generating(path):
                path.write_bytes(b"generated")
    (work/"master.wav").write_bytes(b"changed after rendering")
    (work/"premix.wav").write_bytes(b"user file")
    (work/"cut_raw.mov").symlink_to(work/"premix.wav")
    media.release(folder)
    assert not (work/"source.mp4").exists()
    assert (work/"master.wav").read_bytes() == b"changed after rendering"
    assert (work/"cut_raw.mov").read_bytes() == b"user file"
    media.release(folder)


@pytest.mark.parametrize("profile", ["puggy", "marketing_tiktok"])
def test_compact_publish_remix_recover_and_export(tmp_path, monkeypatch, profile):
    env = Env(tmp_path/"fixture")
    case = env.full_episode(segments={"G01": [2500], "G02": [2500]})
    delivery = case["delivery"]["deliveryId"]
    with env.db() as db:
        db.execute("UPDATE project SET config_id=? WHERE id=?", (profile, case["pid"]))
        db.execute("UPDATE kickoff SET spec=? WHERE episode_id=?", ('{"targetDuration":"story_driven"}', case["eid"]))
        db.commit()
    wb = env.wb
    data = wb.store.root
    queue = VideoQueue(data)
    folder = queue.root/delivery/"finecut"
    work = folder/media.WORK
    folder.mkdir(parents=True)
    def create(name, *args):
        path = data/name
        subprocess.run(["ffmpeg", "-v", "error", *args, str(path)], check=True)
        return path
    videos = [create(f"source-{i}.mp4", "-f", "lavfi", "-i", f"color=c={color}:s=108x192:r=30:d=2.5",
                     "-f", "lavfi", "-i", f"sine=frequency={300+i*200}:duration=2.5",
                     "-c:v", "libx264", "-c:a", "aac", "-shortest") for i,color in enumerate(["gray","purple"])]
    bgm = create("score.wav", "-f","lavfi","-i","sine=frequency=700:duration=2")
    inputs = dict(bgm=bgm.name,bgmSha256=file_sha256(bgm),clips=[dict(segment=f"G0{i+1}",video=p.name,sha256=file_sha256(p),
                             review=dict(usableStart=0,usableEnd=2.5)) for i,p in enumerate(videos)])
    write_atomic(folder/"inputs.json",canonical(inputs))
    with queue.db() as db:
        db.execute("INSERT INTO soundtrack(delivery,state,handoff,brief) VALUES(?,'已就绪',?,'{}')",
                   (delivery,str((folder/"inputs.json").relative_to(data))))
    cuts = [dict(segment="G01",start=0,end=2,speed=1,note="hold"),dict(segment="G02",start=0,end=2,speed=1,note="dialogue")]
    def plan(data, delivery, work, inputs, changes, baseline, previous, retry, hold_revision=None):
        current = cuts
        if hold_revision:
            current = [dict(cuts[0],end=.5),dict(cuts[0],start=1),cuts[1]]
            bundledfinecut.check_hold_revision(current, hold_revision)
        value = dict(cuts=current,dialogueDurations={},events=[],musicBreaks=[],summary="sample",
                     baseGain=-7,exactTiming=["G01","G02"],
                     cutaways=[dict(segment="G02",start=.5,end=.8,sourceSegment="G01",sourceStart=0)])
        filmconversation.keep_previous_reply(work/"expert-plan.json")
        write_atomic(work/"expert-plan.json",canonical(dict(plan=value)))
        return value
    monkeypatch.setattr(bundledfinecut,"editing_plan",plan)
    monkeypatch.setattr(bundledfinecut,"episode_expert",lambda *a:(None,None,None,folder))
    # No external review dispatch; keep its durable messages through the same publication path.
    def review(data, delivery, movie, directory, *args, **kwargs):
        for name in ["finecut_review", "finecut_decision"]:
            p=directory/(name+".json")
            filmconversation.keep_previous_reply(p)
            write_atomic(p,canonical(dict(result=dict(action="adopt",reason="fixture review"))))
        return dict(decision="adopt")
    monkeypatch.setattr("workbench.videoreview.verify_movie",review)
    def published():
        filmedit.advance(wb,queue)
        st=filmedit.status(folder)
        assert st["state"]=="已出片",st
        assert not media.read(work/media.LEDGER)["files"]
        assert not (work/"source.mp4").exists()
        return st
    first=published()
    frozen=media.recipe(work)
    assert bool(frozen["timeline"]["outro"]) == (profile=="puggy")
    first_hash = file_sha256(folder/"final.mp4")
    result=audioremix.remix_existing_music(queue,delivery)
    assert file_sha256(folder/"上一版成片.mp4") == first_hash
    assert result["audioRemix"]["videoPacketsUnchanged"]
    assert media.recipe(work)["audioRemix"]["movieSha256"]==file_sha256(folder/"final.mp4")
    assert not (work/"音轨修复/original.mp4").exists()
    assert not media.read(work/media.LEDGER)["files"]
    scope=dict(revision=first["published"],inputSha256=filmedit.sha256_bytes(canonical(inputs)),segment="G01",
               window=[.5,1.5],retainSeconds=.5,previousCuts=cuts,bgmGain=-7)
    write_atomic(work/"局部返修交接.json",canonical(scope))
    assert filmedit.authorize_recovery(folder)
    published()
    frozen=media.recipe(work)
    assert frozen["request"]["preserveSourceFrame"]
    assert len(frozen["timeline"]["clips"])==3
    assert any(m["title"]=="剪辑表已完成" for m in filmconversation.messages(queue,delivery,"finecut",dict(cut=filmedit.status(folder))))
    skill=bundledfinecut.SKILL
    res=subprocess.run(["python3",str(skill/"launch.py"),"finecut/capcut_export.py","build",str(work),profile],
                       capture_output=True,text=True)
    assert res.returncode==0,res.stdout+res.stderr
    draft=media.read(work/"capcut"/profile/"draft_info.json")
    video=next(t for t in draft["tracks"] if t["type"]=="video")
    assert len(video["segments"])==3+int(profile=="puggy")
    assert len(draft["materials"]["videos"])==2+int(profile=="puggy")
    with queue.db() as db:
        db.execute("INSERT INTO episode_control(delivery,ended) VALUES(?,1) ON CONFLICT(delivery) DO UPDATE SET ended=1", (delivery,))
    filmedit.advance(wb, queue)
    assert not (folder/"上一版成片.mp4").exists()
    assert (folder/"final.mp4").is_file()


def test_publication_replays_after_movie_switch(tmp_path):
    folder = tmp_path/"delivery/finecut"
    folder.mkdir(parents=True)
    work = folder/media.WORK
    media.start(work)
    final = folder/"final.mp4"
    candidate = folder/"rendering.mp4"
    for data in (b"first", b"second"):
        candidate.write_bytes(data)
        media.stage_publication(folder, candidate, {"published": data.decode()}, {"timeline": {}})
        assert media.finish_publication(folder)
    assert (folder/"上一版成片.mp4").read_bytes() == b"first"
    candidate.write_bytes(b"third")
    media.stage_publication(folder, candidate, {"published": "third"}, {"timeline": {}})
    media.remember_previous(folder, final, media.recipe(work))
    candidate.replace(final)
    assert media.finish_publication(folder)
    assert media.recipe(work)["movieSha256"] == file_sha256(final)
    assert (folder/"上一版成片.mp4").read_bytes() == b"second"
    assert not media.finish_publication(folder)
