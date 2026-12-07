import json
import shutil
import subprocess

import pytest

from helpers import Env
from workbench import filmedit
from workbench.videoqueue import VideoQueue


def test_music_break_uses_rendered_cut_edges_and_preserves_interior_cues(monkeypatch):
    from workbench.bundledfinecut import SKILL
    monkeypatch.syspath_prepend(str(SKILL / "finecut"))
    from workbench_run import music_break_window

    offset = 70.2333
    clip = dict(start=9.5, end=10.733333, speed=1)
    cut = dict(src0=2392/30, src1=2429/30, out0=65.6333, out1=66.8667)
    gap = dict(start=clip["start"], end=clip["end"])
    assert music_break_window(gap, clip, cut, offset) == (cut["out0"], cut["out1"])
    sped = dict(clip, speed=2)
    assert music_break_window(gap, sped, dict(cut, out1=66.2667), offset) == (65.6333, 66.2667)
    # A beat adjustment extended the cut. The original music cue is now inside it.
    longer = dict(cut, src1=cut["src1"]+1/30, out1=66.9)
    expected = cut["out0"] + offset + gap["end"] - cut["src0"]
    assert music_break_window(gap, clip, longer, offset)[1] == pytest.approx(expected)
    brief = dict(start=10, end=10.00012)
    start, end = music_break_window(brief, sped, cut, offset)
    assert end-start == pytest.approx(.00006)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_mixer_renders_very_short_fades(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from workbench.bundledfinecut import SKILL
    monkeypatch.syspath_prepend(str(SKILL / "finecut"))
    from render import mix

    audio = str(tmp_path/"tone.wav")
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=frequency=440:duration=2",audio], check=True)
    music = [dict(out0=0, out1=1.25, bgm0=0, fade_in=.00005),
             dict(out0=1.5, out1=1.5001, bgm0=.5, fade_out=.00005)]
    stems = mix(SimpleNamespace(total=2), str(tmp_path), bgm=audio, music=music, raw_audio=audio)
    samples = subprocess.check_output(["ffmpeg","-v","error","-i",stems["bgm"],"-ac","1","-ar","48000","-f","s16le","-"])
    assert len(samples)==2*48000*2 and any(samples[:48000])
    assert not any(samples[round(1.51*48000)*2:])


def test_local_hold_repair_requires_original_cuts_outside_window():
    from workbench.bundledfinecut import check_hold_revision

    first = dict(segment="s1", start=0, end=7.5, speed=1)
    next_cut = dict(segment="s2", start=0, end=9.25, speed=1)
    scope = dict(segment="s1", previousCuts=[first, next_cut], window=[2.1, 4.25], retainSeconds=.7)
    revised = [dict(first, end=2.6), dict(first, start=4.05), next_cut]
    check_hold_revision(revised, scope)
    for wrong in ([*revised[:2], dict(next_cut, end=9)],
                  [dict(first, end=1.9), dict(first, start=3.55), next_cut],
                  [first, next_cut], [*revised[:1], dict(revised[1], speed=2), next_cut]):
        with pytest.raises(ValueError):
            check_hold_revision(wrong, scope)


@pytest.mark.parametrize("state,recovered", [("修改受阻", True), ("精剪待恢复", False), ("渲染中", False), ("已出片", False)])
def test_finecut_recovery_clears_local_validation_failure_only(tmp_path, state, recovered):
    receipt = dict(state=state, error="声音事件超出保留画面", published="previous", revision="current")
    path = tmp_path / "render.json"
    path.write_text(json.dumps(receipt))
    assert filmedit.authorize_recovery(tmp_path) is recovered
    saved = json.loads(path.read_text())
    assert saved["published"] == "previous" and saved["revision"] == "current"
    if recovered:
        assert saved["state"] == "等待恢复精剪" and saved["error"] == ""
    else:
        assert saved == receipt


def test_resume_dispatch_releases_blocked_finecut_only_once(tmp_path):
    queue = VideoQueue(tmp_path)
    folder = queue.root / "episode" / "finecut"
    folder.mkdir(parents=True)
    receipt = dict(state="修改受阻", error="配乐混音失败", revision="original", hasUserChanges=False)
    path = folder / "render.json"
    path.write_text(json.dumps(receipt))
    queue.pause("episode", True)
    assert filmedit.status(folder) == receipt
    queue.pause("episode", False)
    resumed = filmedit.status(folder)
    assert resumed["state"] == "等待恢复精剪" and not resumed["error"]
    assert resumed["revision"] == "original"
    queue.pause("episode", False)
    assert filmedit.status(folder) == resumed


def test_scheduler_recovers_saved_mixer_failure_without_manual_retry(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from workbench import bundledfinecut

    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [8000]})
    delivery = case["delivery"]["deliveryId"]
    with env.db() as db:
        db.execute("UPDATE project SET config_id='puggy' WHERE id=?", (case["pid"],))
    queue = VideoQueue(env.wb.store.root)
    folder = queue.root / delivery / "finecut"
    work = folder / "精剪过程"
    work.mkdir(parents=True)
    source = folder / "inputs.json"
    source.write_text('{"clips":[]}')
    with queue.db() as db:
        db.execute("INSERT INTO soundtrack(delivery,state,handoff,brief) VALUES(?,'已就绪',?,'{}')",
                   (delivery, str(source.relative_to(queue.data))))
    error = "subprocess.CalledProcessError: Command '['ffmpeg', '-filter_complex', '[0:a]atrim=0:2,afade=t=in'"
    old = dict(state="修改受阻", revision=filmedit.revision_for(source, []), recoveryVersion=2, error=error)
    path = folder / "render.json"
    path.write_text(json.dumps(old))
    # The scheduler must respect a director pause even for a recognized old failure.
    queue.pause(delivery, True)
    filmedit.advance(env.wb, queue)
    assert filmedit.status(folder) == old
    # An already active queue, as on installations that resumed before the fix.
    with queue.db() as db:
        db.execute("UPDATE episode_control SET paused=0 WHERE delivery=?", (delivery,))
    attempts = []

    def encode(data, did, inputs, changes, output):
        attempts.append(did)
        if len(attempts) == 1:
            with monkeypatch.context() as patch:
                patch.setattr(bundledfinecut.subprocess, "run", lambda *a, **kw: SimpleNamespace(
                    returncode=1, stderr="Invalid audio duration\nTraceback (most recent call last):\n"+error))
                bundledfinecut.run_skill("finish",work)
        output.write_bytes(b"reviewed")
    monkeypatch.setattr(bundledfinecut, "render", encode)
    filmedit.advance(env.wb, queue)
    waiting = filmedit.status(folder)
    assert waiting["state"] == "等待自动重试" and "Invalid audio duration" in waiting["error"]
    filmedit.advance(env.wb, queue)
    assert attempts == [delivery]
    monkeypatch.setattr(filmedit.time, "time", lambda: waiting["retryAt"]+1)
    filmedit.advance(env.wb, queue)
    assert filmedit.status(folder)["state"] == "已出片"
    filmedit.advance(env.wb, queue)
    assert attempts == [delivery, delivery]


@pytest.mark.parametrize("start,end", [(0, 4.1), (1, 4.1), (6.5, 8.9)])
def test_music_break_can_end_with_retained_cut(start, end):
    from workbench.bundledfinecut import check_plan

    plan = dict(summary="", events=[dict(segment="s1", second=0, name="动作声")],
                cuts=[dict(segment="s1", start=a, end=b, speed=1, note="保留动作")
                      for a, b in [(0, 4.1), (6.5, 8.9)]],
                musicBreaks=[dict(segment="s1", start=start, end=end)])
    check_plan(plan, {"s1": dict(review=dict(usableStart=0, usableEnd=9))})


@pytest.mark.parametrize("field,item,label", [
    ("events", dict(segment="s1", second=4.1, name="动作声"), "声音事件"),
    ("events", dict(segment="s1", second=5, name="动作声"), "声音事件"),
    ("musicBreaks", dict(segment="s1", start=0, end=8.9), "停乐区间"),
    ("musicBreaks", dict(segment="s1", start=0, end=4.2), "停乐区间"),
    ("musicBreaks", dict(segment="s1", start=2, end=2), "停乐区间"),
    ("musicBreaks", dict(segment="s1", start=3, end=2), "停乐区间"),
])
def test_sound_timing_rejects_removed_frames_and_reports_the_item(field, item, label):
    from workbench.bundledfinecut import check_plan

    plan = dict(summary="", events=[], musicBreaks=[],
                cuts=[dict(segment="s1", start=a, end=b, speed=1, note="保留动作")
                      for a, b in [(0, 4.1), (6.5, 8.9)]])
    plan[field] = [item]
    with pytest.raises(ValueError, match=f"s1 第 1 项{label}.*本段保留区间：0–4.1 秒、6.5–8.9 秒"):
        check_plan(plan, {"s1": dict(review=dict(usableStart=0, usableEnd=9))})


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),reason="requires FFmpeg")
def test_revision_from_chat_reuses_media_and_changes_movie(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={"G01":[8000],"G02":[8000]})
    eid, delivery=case["eid"], case["delivery"]["deliveryId"]
    with env.db() as db:
        db.execute("UPDATE film_start SET state='已开工',delivery=? WHERE episode_id=?", (delivery,eid))
        db.commit()
    data=wb.store.root
    queue=VideoQueue(data)
    folder=queue.root/delivery/"finecut"
    folder.mkdir(parents=True)
    source=folder/"clip.mp4"
    bgm=folder/"music.wav"
    def generate(*args):
        subprocess.run(["ffmpeg","-nostdin","-loglevel","error",*args],check=True)
    generate("-f","lavfi","-i","color=size=96x128:rate=30:duration=1","-c:v","libx264",str(source))
    generate("-f","lavfi","-i","sine=frequency=400:duration=0.4",str(bgm))
    handoff=folder/"inputs.json"
    handoff.write_text(json.dumps(dict(bgm=str(bgm.relative_to(data)),clips=[
        dict(segment=s,video=str(source.relative_to(data)),review=dict(usableStart=0,usableEnd=1)) for s in ["G01","G02"]])))
    with queue.db() as db:
        db.execute("INSERT INTO soundtrack(delivery,state,handoff,brief) VALUES(?,'已就绪',?,'{}')",(delivery,str(handoff.relative_to(data))))
    filmedit.advance(wb,queue)
    def metrics():
        path=folder/"final.mp4"
        from array import array
        raw=subprocess.check_output(["ffmpeg","-loglevel","error","-i",str(path),"-map","0:a","-ac","1","-f","s16le","-"])
        rms=(sum(x*x for x in array("h",raw))/(len(raw)/2))**.5
        return float(filmedit.probe(path)["format"]["duration"]),rms
    duration,volume=metrics()
    assert wb.episode_view(eid)["productionStatus"]["finecut"]
    assert wb.episode_view(eid)["productionStatus"]["package"]
    expert=wb.episode_view(eid)["kickoff"]["executor_plan"]["expert"]["provider"]
    new_ops=[dict(action="trim_head",segment="G02",value=.5),dict(action="bgm_db",segment="",value=-22)]
    wb.executors[expert].script.append(lambda req:{"reply":"收紧第 2 段开头并压低音乐。","edits":new_ops})
    turn=wb.send_free_chat(case["pid"],"第二段开头剪半秒，音乐降 6 分贝",expert,episode_id=eid,stage="finecut",delivery_id=delivery)
    wb.execute_free_chat(turn["turnId"],turn["attemptId"])
    wb.execute_free_chat(turn["turnId"],turn["attemptId"])
    assert not wb.episode_view(eid)["productionStatus"]["finecut"]
    assert len(wb.film_chat_context(eid,"finecut",delivery)["剪辑修改记录"])==1
    filmedit.advance(wb,queue)
    revised,quieter=metrics()
    assert wb.episode_view(eid)["productionStatus"]["finecut"]
    assert revised==pytest.approx(duration-.5,abs=.05)
    assert .43 < quieter/volume < .57
    stamp=(folder/"final.mp4").stat().st_mtime_ns
    filmedit.advance(wb,queue)
    assert (folder/"final.mp4").stat().st_mtime_ns==stamp


@pytest.mark.parametrize("body_seconds, expected_calls", [(58, 1), (60.77, 1), (81, 1), (57, 2)])
def test_planning_range_does_not_trigger_recut(tmp_path, monkeypatch, body_seconds, expected_calls):
    from types import SimpleNamespace
    from workbench import bundledfinecut

    (tmp_path / "03_精剪交接.md").write_text("规划 70–80 秒")
    (tmp_path / "outro-duration.json").write_text("2")
    (tmp_path / "体检").mkdir()
    (tmp_path / "体检/analysis.json").write_text('{"issues":[],"shots":[],"contact_sheets":[]}')
    (tmp_path / "bgm_beats.json").write_text('{"bpm":110,"downbeats":[],"duration":90}')
    (tmp_path / "segments.json").write_text('{"segments":[]}')
    calls = []

    def start(req):
        calls.append(req)
        seconds = body_seconds if len(calls) == 1 else 58
        cut = dict(segment="SEG01", start=0, end=seconds, speed=1, note="保留动作")
        return SimpleNamespace(ok=True, structured=dict(cuts=[cut], summary="", events=[], musicBreaks=[]))

    monkeypatch.setattr(bundledfinecut, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, tmp_path))
    inputs = dict(clips=[dict(segment="SEG01", review=dict(usableStart=0, usableEnd=90))], bgmSha256="test")
    result = bundledfinecut.editing_plan(tmp_path, "test", tmp_path, inputs)
    assert len(calls) == expected_calls
    assert result["cuts"][0]["end"] + 2 >= 60


def test_adopted_dialogue_overrides_visual_trim_and_planner_cache(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from workbench import bundledfinecut as cut

    (tmp_path/"交接来源").mkdir()
    (tmp_path/"交接来源/剧本.json").write_text(json.dumps({"shootingSegments":[
        {"id":"s1","dialogue":"Wait for me!"}, {"id":"s2","dialogue":"无对白。"}]}))
    (tmp_path/"03_精剪交接.md").write_text("压缩停顿")
    (tmp_path/"outro-duration.json").write_text("2")
    (tmp_path/"体检").mkdir()
    (tmp_path/"体检/analysis.json").write_text('{"issues":[],"shots":[],"contact_sheets":[]}')
    (tmp_path/"bgm_beats.json").write_text('{"bpm":100,"downbeats":[],"duration":90}')
    (tmp_path/"segments.json").write_text(json.dumps({"segments":[
        {"rough_t0":0,"rough_t1":15}, {"rough_t0":15,"rough_t1":66}]}))
    inputs = dict(clips=[dict(segment=s, review=dict(usableStart=1, usableEnd=end)) for s,end in [("s1",14),("s2",50)]], bgmSha256="music")
    calls = []
    def start(req):
        calls.append(req)
        plan = dict(summary="", events=[], musicBreaks=[], cuts=[
            dict(segment="s1",start=1,end=5,speed=1,note="保留反应前半"),
            dict(segment="s1",start=7,end=12,speed=1,note="跳过说话"),
            dict(segment="s2",start=1,end=47,speed=1,note="保留动作")])
        if req.schema is cut.REPLAN:
            # First attempt only describes a change. Second supplies a visual correction.
            plan.update(cutaways=[] if len(calls)==2 else [dict(segment="s1", start=2, end=4, sourceSegment="s2", sourceStart=6)],
                        visualChecks=[dict(before=dict(start=2,end=4),after=dict(start=2,end=4))],
                        reframes=[] if len(calls)==2 else [dict(segment="s1",start=2,end=4,zoom=2,x=0.8,y=0.3)])
        return SimpleNamespace(ok=True, structured=plan)
    monkeypatch.setattr(cut,"episode_expert",lambda *_:(SimpleNamespace(start=start),{},{},tmp_path))
    plan = cut.editing_plan(tmp_path,"test",tmp_path,inputs)
    assert "Wait for me!" in calls[0].prompt and "压缩停顿" in calls[0].prompt
    assert [(c["segment"],c["start"],c["end"],c["speed"]) for c in plan["cuts"]] == [("s1",0,15,1),("s2",1,47,1)]
    assert cut.editing_plan(tmp_path,"test",tmp_path,inputs)==plan and len(calls)==1
    feedback = [dict(text="按剧本修改第一段的接点",edits=[dict(action="replan",segment="",value=0)])]
    revised = cut.editing_plan(tmp_path,"test",tmp_path,inputs, feedback)
    assert revised["cutaways"][0]["sourceSegment"] == "s2" and revised["cuts"][0] == plan["cuts"][0]
    assert revised["cuts"][1]==plan["cuts"][1]
    assert "没有可执行" in calls[2].prompt
    assert len(calls)==3 and feedback[0]["text"] in calls[1].prompt


def test_revision_mode_queues_feedback_even_if_expert_only_explains(tmp_path):
    env = Env(tmp_path)
    case = env.full_episode(segments={"G01":[8000],"G02":[8000]})
    with env.db() as db:
        db.execute("UPDATE project SET config_id='puggy' WHERE id=?", (case["pid"],))
        db.commit()
    wb, eid, pid = env.wb, case["eid"], case["pid"]
    delivery = case["delivery"]["deliveryId"]
    provider = wb.episode_view(eid)["kickoff"]["executor_plan"]["expert"]["provider"]
    previous = thread = None
    for mode in ("discuss", "revise"):
        wb.executors[provider].script.append(lambda _: {"reply":"对白剪断了。", "edits":[]})
        turn = wb.send_free_chat(pid,"第一段的对白被截断了",provider,thread_id=thread,previous=previous,
                                 episode_id=eid,stage="finecut",delivery_id=delivery,finecut_mode=mode)
        previous, thread = turn["turnId"], turn["threadId"]
        wb.execute_free_chat(previous, turn["attemptId"])
        latest = wb.free_chat(pid,episode_id=eid,stage="finecut")["turns"][-1]
        assert latest["status"] == "succeeded" and latest["editQueued"] == (mode=="revise")
    changes = wb.film_chat_context(eid, "finecut", delivery)["剪辑修改记录"]
    assert changes == [dict(text="第一段的对白被截断了",edits=[dict(action="replan",segment="G01",value=0)])]


@pytest.mark.skipif(not shutil.which("ffmpeg"),reason="requires FFmpeg")
def test_visual_revision_changes_only_requested_frames_and_preserves_audio(tmp_path, monkeypatch):
    from workbench.bundledfinecut import SKILL
    monkeypatch.syspath_prepend(str(SKILL/"finecut"))
    from render import Timeline, render_video
    from source_versions import fingerprint
    source = tmp_path/"source.mp4"
    subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i","smptebars=size=160x96:rate=30",
                    "-f","lavfi","-i","sine=frequency=400","-t","1","-c:v","libx264","-c:a","aac",str(source)],check=True)
    (tmp_path/"体检").mkdir()
    (tmp_path/"体检/analysis.json").write_text(json.dumps(dict(source_fingerprint=fingerprint(source))))
    def rendered(fx):
        render_video(Timeline([(0,1,fx,"")]),str(source),str(tmp_path))
        path=str(tmp_path/"cut_raw.mov")
        def decode(*args):
            return subprocess.check_output(["ffmpeg","-v","error","-i",path,*args,"pipe:1"])
        return decode("-an","-pix_fmt","gray","-f","rawvideo"), decode("-vn","-f","s16le")
    old,audio = rendered(None)
    new,new_audio = rendered(dict(reframes=[dict(first=10,stop=20,zoom=2,x=.9,y=.5)]))
    assert audio == new_audio and len(old)==len(new)==30*160*96
    def diff(frame):
        a=frame*160*96; b=a+160*96
        return sum(abs(i-j) for i,j in zip(old[a:b],new[a:b]))/(b-a)
    assert diff(9)<2 and diff(10)>10 and diff(19)>10 and diff(20)<2


def test_failed_feedback_review_retries_and_preserves_published_movie(tmp_path, monkeypatch):
    from workbench import bundledfinecut as cut
    from workbench.storage import file_sha256, sha256_bytes, canonical
    (tmp_path/"inputs.json").write_text("{}")
    revision=sha256_bytes(canonical([file_sha256(tmp_path/"inputs.json"),[]]))
    (tmp_path/"render.json").write_text(json.dumps(dict(published=revision,state="渲染中")))
    (tmp_path/"final.mp4").write_bytes(b"old")
    changes = [dict(text="关门后下一镜不能重新敞开", edits=[dict(action="replan",segment="",value=0)])]
    calls=[]
    monkeypatch.setattr(cut,"run_skill",lambda *_: None)
    def plan(*args):
        calls.append(args[-1])
        value = dict(cuts=[dict(segment='S01', start=0, end=1, speed=1)], musicBreaks=[])
        (args[2]/'expert-plan.json').write_text(json.dumps(dict(plan=value)))
        return value
    monkeypatch.setattr(cut,"editing_plan",plan)
    def rendered(work,*_):
        path=work/"candidate.mp4"
        path.write_bytes(b"candidate")
        (work/'timeline.json').write_text(json.dumps(dict(clips=[dict(out0=0,out1=1)])))
        return path
    monkeypatch.setattr(cut,"render_plan",rendered)
    def reject(data, delivery, work, before, after, feedback, plan):
        assert before.read_bytes()==b"old" and after.read_bytes()==b"candidate"
        assert feedback==changes[0]["text"]
        raise cut.FeedbackMismatch("S01 新版门仍然打开")
    monkeypatch.setattr(cut,"verify_feedback",reject)
    with pytest.raises(cut.FinecutRevisionPending,match="门仍然打开"):
        cut.render(tmp_path,"delivery",dict(clips=[dict(segment='S01',video='source.mp4')],bgm="bgm.wav",bgmSha256="test"), changes, tmp_path/"rendering.mp4")
    assert calls[0] is None and len(calls)==2 and "新版门仍然打开" in calls[1]["验收意见"]
    # A fresh scheduler pass starts with the exact retained correction.
    with pytest.raises(cut.FinecutRevisionPending,match="门仍然打开"):
        cut.render(tmp_path,"delivery",dict(clips=[dict(segment='S01',video='source.mp4')],bgm="bgm.wav",bgmSha256="test"),changes,tmp_path/"rendering.mp4")
    assert calls[2]==calls[1] and len(calls)==4
    assert (tmp_path/"final.mp4").read_bytes()==b"old" and not (tmp_path/"rendering.mp4").exists()


def test_targeted_revision_preserves_unrequested_segments():
    from workbench.bundledfinecut import check_revision
    clips = [dict(segment=s,start=0,end=10,speed=1) for s in ("s1","s2")]
    base = dict(cuts=clips, musicBreaks=[])
    revised = dict(base,cuts=[clips[0],dict(clips[1],end=9)], reframes=[dict(segment="s1",start=2,end=3,zoom=2,x=.5,y=.5)],
                   visualChecks=[dict(before=dict(start=2,end=3),after=dict(start=2,end=3))])
    with pytest.raises(ValueError,match="s2 不在本次反馈"):
        check_revision(revised,base,[dict(out0=0,out1=10),dict(out0=10,out1=20)])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_cutaway_uses_selected_frames_and_keeps_original_audio(tmp_path, monkeypatch):
    from workbench.bundledfinecut import SKILL, check_revision
    monkeypatch.syspath_prepend(str(SKILL/"finecut"))
    from render import Timeline, render_video
    from workbench_run import cutaway_frames
    from source_versions import fingerprint

    rough = tmp_path/"rough.mp4"
    subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i",
                    "nullsrc=s=96x64:r=30,geq=lum=20+3*N:cb=128:cr=128",
                    "-f","lavfi","-i","aevalsrc=sin(2*PI*(200*t+80*t*t)):s=48000",
                    "-t","2","-c:v","libx264","-crf","0","-c:a","aac",str(rough)],check=True)
    (tmp_path/"体检").mkdir()
    (tmp_path/"体检/analysis.json").write_text(json.dumps(dict(source_fingerprint=fingerprint(rough))))
    sources = {"A":dict(rough_t0=0,rough_t1=1), "B":dict(rough_t0=1,rough_t1=2)}
    clip = dict(segment="B",start=0,end=1,speed=1)
    replacement = dict(segment="B",start=.2,end=.5,sourceSegment="A",sourceStart=.1)
    edits = [replacement,dict(segment="B",start=.5,end=.6,sourceSegment="B",sourceStart=0)]
    plan = dict(cuts=[clip], reframes=[],cutaways=edits,musicBreaks=[],
                visualChecks=[dict(before=dict(start=.2,end=.6),after=dict(start=.2,end=.6))])
    check_revision(plan,None,source_frames={"A":30,"B":30})
    with pytest.raises(ValueError,match="源素材"):
        check_revision(dict(plan,cutaways=[dict(replacement,sourceStart=.9)]),None,source_frames={"A":30,"B":30})
    def decode(path, *args):
        return subprocess.check_output(["ffmpeg","-v","error","-i",str(path),*args,"pipe:1"])
    def levels(path):
        pixels=decode(path,"-an","-pix_fmt","gray","-f","rawvideo")
        return list(pixels[::96*64])
    movie = tmp_path/"cut_raw.mov"
    render_video(Timeline([(1,2,None,"")]),str(rough),str(tmp_path))
    original_audio = decode(movie,"-vn","-f","s16le")
    frames = cutaway_frames(clip, sources, edits)
    render_video(Timeline([(1,2,dict(cutaways=frames),"")]),str(rough),str(tmp_path))
    assert decode(movie,"-vn","-f","s16le") == original_audio
    original = levels(rough)
    assert levels(movie) == pytest.approx(original[30:36]+original[3:12]+original[30:33]+original[48:60],abs=1)


def test_story_driven_episode_skips_sixty_second_floor_while_over_60_enforces_it(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    from workbench import bundledfinecut as cut

    db_path = tmp_path / "workbench.sqlite"
    # This duration-only fixture deliberately has no project/profile tables.
    monkeypatch.setattr(cut, "episode_editing_policy", lambda *_: dict(includeBrandOutro=True, instructions=""))
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE delivery(id TEXT PRIMARY KEY, episode_id TEXT)")
        db.execute("CREATE TABLE kickoff(episode_id TEXT PRIMARY KEY, spec TEXT)")
        db.execute("INSERT INTO delivery VALUES('d-story','e-story'),('d-60','e-60')")
        db.execute("INSERT INTO kickoff VALUES('e-story',?),('e-60',?)",
                   (json.dumps({"targetDuration": "story_driven"}), json.dumps({"targetDuration": "over_60"})))
    assert cut.episode_min_final_seconds(tmp_path, "d-story") == 0
    assert cut.episode_min_final_seconds(tmp_path, "d-60") == 60

    work = tmp_path / "work"
    work.mkdir()
    (work / "03_精剪交接.md").write_text("全片自然节奏约 38 秒")
    (work / "outro-duration.json").write_text("2")
    (work / "体检").mkdir()
    (work / "体检/analysis.json").write_text('{"issues":[],"shots":[],"contact_sheets":[]}')
    (work / "bgm_beats.json").write_text('{"bpm":110,"downbeats":[],"duration":60}')
    (work / "segments.json").write_text('{"segments":[]}')
    calls = []

    def start(req):
        calls.append(req)
        return SimpleNamespace(ok=True, structured=dict(
            cuts=[dict(segment="SEG01", start=0, end=38, speed=1, note="按故事自然收束")],
            summary="", events=[], musicBreaks=[]))

    work60 = tmp_path / "work60"
    shutil.copytree(work, work60)
    monkeypatch.setattr(cut, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, work))
    inputs = dict(clips=[dict(segment="SEG01", review=dict(usableStart=0, usableEnd=40))], bgmSha256="test")
    # Pre-publication director note (baseline is None) must not demand visualChecks against a nonexistent old movie.
    pre_note = [dict(text="允许这次少于60秒", edits=[dict(action="replan", segment="", value=0)])]
    story_plan = cut.editing_plan(tmp_path, "d-story", work, inputs, pre_note)
    assert len(calls) == 1
    assert story_plan["cuts"][0]["end"] == 38
    assert "无 60 秒下限" in calls[0].prompt

    monkeypatch.setattr(cut, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, work60))
    with pytest.raises(ValueError, match="至少需要 60 秒"):
        cut.editing_plan(tmp_path, "d-60", work60, inputs)


@pytest.mark.parametrize("profile", ["puggy", "marketing_tiktok"])
def test_unknown_finecut_stops_without_spinning_and_recovers_on_retry(tmp_path, monkeypatch, profile):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from workbench import bundledfinecut as cut, mediarequests
    from workbench.executors.base import ExecOutcome
    from workbench.storage import canonical
    from workbench.videoapi import router

    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments={"G01": [8000]})
    eid, delivery = case["eid"], case["delivery"]["deliveryId"]
    with env.db() as db:
        db.execute("UPDATE project SET config_id=? WHERE id=?", (profile, case["pid"]))
        db.execute("UPDATE film_start SET state='已开工',delivery=? WHERE episode_id=?", (delivery, eid))
        db.commit()
    data = wb.store.root
    queue = VideoQueue(data)
    folder = queue.root / delivery / "finecut"
    folder.mkdir(parents=True)
    handoff = folder / "inputs.json"
    handoff.write_text(json.dumps(dict(bgm="bgm.wav", bgmSha256="test", clips=[
        dict(segment="G01", video="clip.mp4", review=dict(usableStart=0, usableEnd=60))])))
    with queue.db() as db:
        db.execute("INSERT INTO soundtrack(delivery,state,handoff,brief) VALUES(?,'已就绪',?,'{}')",
                   (delivery, str(handoff.relative_to(data))))

    work = folder / "精剪过程"
    (work / "交接来源").mkdir(parents=True)
    (work / "交接来源/剧本.json").write_text('{"shootingSegments":[]}')
    (work / "03_精剪交接.md").write_text("测试交接")
    (work / "outro-duration.json").write_text("2")
    (work / "体检").mkdir()
    (work / "体检/analysis.json").write_text('{"issues":[],"shots":[],"contact_sheets":[]}')
    (work / "bgm_beats.json").write_text('{"bpm":110,"downbeats":[],"duration":65}')
    (work / "segments.json").write_text('{"segments":[]}')

    attempts = []

    def start(req):
        attempts.append(req.attempt)
        marker = req.workdir / f"api-dispatch-{req.attempt}.json"
        if req.attempt == 1:
            marker.write_bytes(canonical(dict(provider="api:test", state="submitted",
                                              transportError="ReadError", totalMs=15000,
                                              clientRequestId="fc-1", purpose="finecut")))
            return ExecOutcome(False, error_class="submission_unknown", diagnostic="ReadError")
        marker.write_bytes(canonical(dict(provider="api:test", state="returned", purpose="finecut")))
        return ExecOutcome(True, structured=dict(
            cuts=[dict(segment="G01", start=0, end=58, speed=1, note="完整保留")],
            summary="", events=[], musicBreaks=[]))

    monkeypatch.setattr(cut, "run_skill", lambda *_: None)
    monkeypatch.setattr(cut, "episode_expert", lambda *_: (SimpleNamespace(start=start), {"model": "test"}, {}, work))

    def fake_render_plan(w, *_):
        out = w / "candidate.mp4"
        out.write_bytes(b"rendered-movie")
        (w / "timeline.json").write_text('{"clips":[]}')
        return out

    monkeypatch.setattr(cut, "render_plan", fake_render_plan)
    monkeypatch.setattr("workbench.videoreview.verify_movie", lambda *a, **k: {"review": {"reason": "ok"}, "decision": {"reason": "ok"}, "audio": "未试听"})

    filmedit.advance(wb, queue)
    assert filmedit.status(folder)["state"] == "精剪待恢复"
    assert json.loads((work / "request.json").read_bytes())["includeBrandOutro"] == (profile == "puggy")
    assert attempts == [1]
    # Repeated scheduler ticks must NOT spin or overwrite the unknown receipt.
    filmedit.advance(wb, queue)
    assert attempts == [1]

    app = FastAPI()
    app.include_router(router(queue, False, wb))
    with TestClient(app) as client:
        res = client.post(f"/api/video/{delivery}/finecut/retry")
        assert res.status_code == 200
    assert mediarequests.next_attempt(work / "expert", "finecut") == 2

    filmedit.advance(wb, queue)
    assert attempts == [1, 2]
    assert filmedit.status(folder)["state"] == "已出片"
    assert (work / "expert/api-dispatch-1.json").is_file()

@pytest.mark.parametrize("text,expected", [
    ("仅修 47.01–47.53 秒", ["S04-P01","S05-P01"]),
    ("修 00:47.01 至 00:47.20", ["S04-P01"]),
    ("第47.20秒的切点", ["S04-P01","S05-P01"]),
    ("只修 47.21–47.53 秒", ["S05-P01"]),
    ("47.2s切点前后衔接", ["S04-P01","S05-P01"]),
    ("仅修 47.01s–47.53 动作", ["S04-P01","S05-P01"]),
    ("仅修 47.21–47.53s替换段", ["S05-P01"]),
])
def test_dispatch_from_reviewed_movie_time(text, expected):
    from workbench.filmedit import replan_targets
    spans = [('S03-P01',0,40), ('S04-P01',40,47.2), ('S05-P01',47.2,50)]
    assert replan_targets(None,None,None,text,[s[0] for s in spans],spans=spans) == expected


def test_e48_chinese_adjacent_seconds_locate_from_timeline_without_llm(tmp_path):
    from workbench.bundledfinecut import bind_reviewed_cuts, executable
    from workbench.filmedit import feedback_windows, replan_targets

    assert feedback_windows("保持30fps导出，共30segments，检查S02-SEG01") == []

    e48_text = (
        "独立复核采样后，认定关键因果与动作衔接仍需返修："
        "①08.64s由MILO得意近景直接切到假猫已呈毛线球身体，缺LEO勾线、假猫腰腹被抽瘪及MILO塞毛巾补腰的可见过程；请在该切点前按S02保留“勾线—抽瘪—补腰”因果，避免跳变。"
        "②35.06–38.12s替换段中假猫约35.5s突然消失、MILO已在沙发位，缺“拖走假猫入掩体并坐上原位”的过渡；请补MILO拖假猫、翻上沙发、拢球坐定的连续动作。"
        "③39.2s接梳毛前补女主人抬眼停半拍的反应，再接持梳梳MILO。"
        "④43.0–46.7s保留两次伸爪取球，并让球被明显压/挪远，形成两次扑空节奏。其余镜头不作全段重剪。"
    )
    segment_ids = [f"S0{i}-SEG01" for i in range(1, 8)]
    spans = [
        ("S01-SEG01", 0.0, 8.6),
        ("S02-SEG01", 8.6, 16.2667),
        ("S03-SEG01", 16.2667, 25.7),
        ("S04-SEG01", 25.7, 32.9333),
        ("S05-SEG01", 32.9333, 41.0333),
        ("S06-SEG01", 41.0333, 49.2667),
        ("S07-SEG01", 49.2667, 58.7333),
    ]
    # Passing None for data/delivery/folder guarantees zero LLM scope calls.
    located = replan_targets(None, None, None, e48_text, segment_ids, spans=spans)
    assert located == ["S02-SEG01", "S05-SEG01", "S06-SEG01"]

    # Out-of-scope timestamps must still map to S07-SEG01 so the scope guard blocks them.
    assert replan_targets(None, None, None, "51.0s画面穿帮", segment_ids, spans=spans) == ["S07-SEG01"]

    # Verify bind_reviewed_cuts binds directly from timeline without calling any scope model.
    plan = dict(
        cuts=[dict(segment=sid, start=0.0, end=round(end - start, 3), speed=1.0, note="") for sid, start, end in spans],
        musicBreaks=[],
    )
    timeline = dict(clips=[dict(out0=start, out1=end, src0=0.0, src1=round(end - start, 3)) for _, start, end in spans])
    (tmp_path / "expert-plan.json").write_text(json.dumps(dict(plan=plan)))
    (tmp_path / "timeline.json").write_text(json.dumps(timeline))
    bound = bind_reviewed_cuts(None, None, tmp_path, dict(验收意见=e48_text, 未通过的剪辑安排=executable(plan)), segment_ids)
    assert bound["targetSegments"] == ["S02-SEG01", "S05-SEG01", "S06-SEG01"]
    round1_targets = {"S01-SEG01", "S02-SEG01", "S03-SEG01", "S05-SEG01", "S06-SEG01"}
    assert not (set(bound["targetSegments"]) - round1_targets)


def test_finecut_structured_revisions_and_unitless_decimal_guard(tmp_path):
    from workbench.bundledfinecut import bind_reviewed_cuts, executable
    from workbench.filmedit import feedback_windows, resolve_structured_revisions

    assert feedback_windows("保持1.0–2.0倍速，音量-3.0–0.0dB，30fps导出") == []
    assert feedback_windows("删去32.95–34.62建立，改接40.58–42.72") == [(32.95, 34.62), (40.58, 42.72)]

    spans = [("S04-SEG01", 25.7, 32.9333), ("S05-SEG01", 32.9333, 41.0333), ("S06-SEG01", 41.0333, 49.2667)]
    ids = [s[0] for s in spans]
    # Exact cutpoint / cross-cutpoint maps to both adjacent segments; explicit segment works directly.
    assert resolve_structured_revisions([dict(start=32.9333, end=32.9333, change="切点衔接")], ids, spans) == ["S04-SEG01", "S05-SEG01"]
    assert resolve_structured_revisions([dict(segment="S05-SEG01", change="只修第五段开头")], ids, spans) == ["S05-SEG01"]
    assert resolve_structured_revisions([dict(start=40.58, end=42.72, change="跨切点收紧")], ids, spans) == ["S05-SEG01", "S06-SEG01"]

    # bind_reviewed_cuts reads structured revisions directly without scraping prose or calling any model.
    plan = dict(cuts=[dict(segment=sid, start=0.0, end=round(end - start, 3), speed=1.0, note="") for sid, start, end in spans], musicBreaks=[])
    timeline = dict(clips=[dict(out0=start, out1=end, src0=0.0, src1=round(end - start, 3)) for _, start, end in spans])
    (tmp_path / "expert-plan.json").write_text(json.dumps(dict(plan=plan)))
    (tmp_path / "timeline.json").write_text(json.dumps(timeline))
    bound = bind_reviewed_cuts(
        None, None, tmp_path,
        dict(验收意见="专家只改第五段，忽略独审提到的其他时间 48.0s",
             revisions=[dict(segment="S05-SEG01", start=33.0, end=35.0, change="删去并排镜头")],
             未通过的剪辑安排=executable(plan)),
        ids,
    )
    assert bound["targetSegments"] == ["S05-SEG01"]
