"""Exercise actual Workbench sound edits and two-role review, with no paid services."""
from types import SimpleNamespace

import pytest

from helpers import Env
from workbench import videoreview, videosegment
from workbench.executors.base import ExecOutcome
from workbench.storage import canonical, file_sha256
from test_h3rework import ORIGINAL
from test_videoformats import TEXT


@pytest.mark.parametrize("fmt,body", [
    ("happywan", TEXT.replace("Music: None", "Music: Gentle horns.")),
    ("h3_official", ORIGINAL.replace("N/A", "Gentle horns.")),
])
def test_unmute_keeps_visual_edits_and_restores_original_track(tmp_path, fmt, body):
    env = Env(tmp_path)
    eid = env.full_episode(segments={"A":[5000], "B":[5000]}, through_plan=True)["eid"]
    calls = len(env.codex.calls)
    art = env.art(eid, "prompts")
    wb = env.wb
    sound = dict(bgm=True, silent=False, dialogue=["Wait, Milo!"], ambience=["Rain."])
    entry = dict(refs=[], prompt_format=fmt, txt=body, sound=sound, generation_settings=dict(audio=True))
    content = dict(segments={"A":entry, "B":entry})
    vid = wb.save_manual(art["id"], None, content, "draft")["versionId"]
    assert wb.set_sound(vid, "A", {"silent":True}, "warn")["needsConfirm"]
    muted = wb.set_sound(vid, "A", {"silent":True}, "mute", confirm=True)["versionId"]
    saved = wb._continuous_version(muted)["segments"]["A"]
    assert not saved["generation_settings"]["audio"] and saved["sound"]["silent"]
    assert "Gentle horns." not in saved["txt"]
    draft = dict(txt=saved["txt"].replace("[Shot 1] ", "[Shot 1] It rains. "), ambience=[], dialogue=[])
    restored = wb.set_sound(muted, "A", {"silent":False}, "restore", draft=draft)["versionId"]
    segments = wb._continuous_version(restored)["segments"]
    assert segments["A"]["txt"] == body.replace("[Shot 1] ", "[Shot 1] It rains. ")
    assert segments["A"]["sound"] == sound and segments["A"]["generation_settings"]["audio"]
    assert segments["B"] == entry
    assert wb._continuous_version(muted)["segments"]["A"] == saved
    assert len(env.codex.calls) == calls


def test_unmute_of_originally_silent_text_without_history():
    from workbench.officialh3 import set_audio
    silent = TEXT.replace("Rain continues under her voice.", "Silent")
    for body in (silent, silent.replace("Sound:\nSilent", "Sound: Silent")):
        plain = set_audio(body, {"silent":False}, False)
        assert plain.startswith(TEXT.partition("Sound:")[0])
        assert "Silent" not in plain and plain.endswith("Music: None")


def review_fixture(tmp_path, monkeypatch, decisions):
    out = tmp_path / "round-0"
    out.mkdir()
    video = out / "result.mp4"
    video.write_bytes(b"isolated-video")
    (out / "trial.json").write_bytes(canonical(dict(status="downloaded", sha256=file_sha256(video))))
    folder = tmp_path / "交接来源"
    folder.mkdir()
    (folder / "剧本.json").write_bytes(canonical(dict(shootingSegments=[dict(id="A", dialogue="Wait, Milo!")])))
    (folder / "制作方案.json").write_bytes(canonical(dict(shots=[
        dict(id="S", segment="A", action="关门", dialogueCues=[dict(text="Wait, Milo!")])])))
    (tmp_path / "manifest.json").write_bytes(canonical(dict(
        files={str(p.relative_to(tmp_path)): file_sha256(p) for p in folder.iterdir()})))
    calls = []
    def frames(video, work, **kw):
        sheet = work / "frames-1.jpg"
        sheet.write_bytes(b"image")
        return dict(format=dict(duration=4),streams=[dict(codec_type="audio")]), [0, 2], [sheet]
    def start(req):
        calls.append(req)
        if req.purpose == "video_review":
            result = dict(decision="局部返工", reason="只看嘴型觉得漏词", observations=["嘴型不一致"],
                usableStart=0, usableEnd=4, stateSecond=None, affectedShots=[1], localChange="重拍补回漏词")
        else:
            assert req.purpose == "video_decision"
            result = decisions.pop(0)
        return ExecOutcome(True, structured=result)
    executor = SimpleNamespace(reads_images=True, start=start)
    monkeypatch.setattr(videoreview, "frame_sheets", frames)
    monkeypatch.setattr(videosegment, "episode_expert", lambda *a: (executor, {}, {}, tmp_path))
    return out, calls


UNHEARD = dict(action="局部返工", reason="从嘴型判断没有说完", affectedShots=[1], localChange="重拍补回漏词")


def test_audio_only_retry_is_rejected_once_then_expert_can_adopt(tmp_path, monkeypatch):
    out, calls = review_fixture(tmp_path, monkeypatch, [
        UNHEARD, dict(action="采用", reason="原声未核实，画面交代了关门。")])
    for _ in range(2):
        result = videosegment.review(tmp_path, "d", "A", out)
        assert result["visualReview"]["decision"] == "采用"
        assert result["independentReview"]["decision"] == "局部返工"
        assert result["audioReview"] == "原声未核实"
    assert [r.purpose for r in calls] == ["video_review", "video_decision", "video_decision"]
    assert all("原声未核实" in r.prompt for r in calls)


def test_no_reshoot_after_two_unverified_verdicts(tmp_path, monkeypatch):
    out, calls = review_fixture(tmp_path, monkeypatch, [UNHEARD, dict(UNHEARD, reworkBasis="audio")])
    for _ in range(2):
        with pytest.raises(ValueError, match="原声未核实"):
            videosegment.review(tmp_path, "d", "A", out)
        assert not (out / "expert/visual-review.json").exists()
    assert [r.purpose for r in calls] == ["video_review", "video_decision", "video_decision"]


def test_visible_failure_with_dialogue_can_still_be_reworked(tmp_path, monkeypatch):
    out, calls = review_fixture(tmp_path, monkeypatch, [
        dict(action="局部返工", reason="门始终开着，后段无法接上", reworkBasis="visual",
             affectedShots=[1],localChange="保持原对白，第1镜关门")])
    result = videosegment.review(tmp_path, "d", "A", out)
    assert result["visualReview"]["decision"] == "局部返工"
    assert result["visualReview"]["localChange"] == "[Shot 1] 保持原对白，第1镜关门"
    assert len(calls) == 2


@pytest.mark.parametrize("fmt,body",[("happywan", TEXT),("h3_official", ORIGINAL)])
def test_unmute_after_saved_visual_revision(tmp_path, fmt, body):
    from workbench import segmentintake
    env = Env(tmp_path)
    eid = env.full_episode(segments={"A":[5000],"B":[5000]},through_plan=True)["eid"]
    aid = env.art(eid,"prompts")["id"]
    sound = dict(silent=False,bgm=False,dialogue=[],ambience=["The waterfall."])
    entry = dict(refs=[],prompt_format=fmt,txt=body,sound=sound,generation_settings=dict(audio=True))
    wb=env.wb
    original = wb.save_manual(aid,None,dict(segments={"A":entry,"B":entry}),"audio-initial")["versionId"]
    muted = wb.set_sound(original,"A",{"silent":True},"audio-mute",confirm=True)["versionId"]
    old = wb._continuous_version(muted)["segments"]["A"]
    fresh = dict(txt=body.replace("[Shot 1] ","[Shot 1] The camera pans. "),refs=[],prompt_format=fmt)
    segmentintake.preserve_audio(fresh,old)
    assert fresh["sound"]["silent"] and not fresh["generation_settings"]["audio"]
    edited = wb.save_manual(aid,muted,dict(segments={"A":fresh,"B":entry}),"audio-edited")["versionId"]
    restored=wb.set_sound(edited,"A",{"silent":False},"audio-restore")["versionId"]
    saved=wb._continuous_version(restored)["segments"]
    assert saved["A"]["txt"]==body.replace("[Shot 1] ","[Shot 1] The camera pans. ")
    assert saved["A"]["sound"]==sound and saved["A"]["generation_settings"]["audio"]
    assert saved["B"]==entry and wb._continuous_version(muted)["segments"]["A"]==old


@pytest.mark.parametrize("profile",["h3","happywan"])
@pytest.mark.parametrize("music",[False,True])
def test_muted_event_writer_keeps_local_picture_change_and_prior_track(tmp_path,monkeypatch,profile,music):
    import json
    from workbench import roleassembly
    from workbench.executors.fake import sections
    from workbench.officialh3 import audio_sections
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={"G01":[4000,5000]},through_plan=True,
        spec_overrides=dict(videoProfileId=profile,videoChannel="none",skipVideoGeneration=True))
    eid=case["eid"]
    monkeypatch.setattr(roleassembly,"paired",lambda _:True)
    calls=[]
    def send(req):
        calls.append(req)
        if len(calls)==1:
            spec=json.loads(sections(req.prompt)["prompt_scaffold"])["G01"]
            return ExecOutcome(True,text=json.dumps(dict(draft=dict(summary="A dog at the door.",
                events=[dict(action="The dog waits."),dict(action="The dog turns.")],
                uses=["Room layout."]*len(spec["refs"]),soundscape="Footsteps.",music="None"))))
        return ExecOutcome(True,text=json.dumps(dict(edits=[dict(before="The dog turns.",after="The dog sits.")])))
    def submit(request,**opts):
        env.codex.script=[send]*2
        rid=wb.create_task(eid,"prompts",request,prompt_images=False,executor={"create":{"provider":"codex"}},**opts)["runId"]
        env.drain(rid)
        with env.db() as db:
            status,diagnostic=db.execute("SELECT status,diagnostic FROM run WHERE id=?",(rid,)).fetchone()
            assert status=="succeeded",diagnostic
        return env.art(eid,"prompts")["versions"][-1]["id"]
    def segment(vid):
        return wb._continuous_version(vid)["segments"]["G01"]
    initial=submit("起草")
    old=segment(initial)
    if music:
        old["txt"]=old["txt"].replace("Music: None","Music: Soft horns.").replace("non_diegetic_music:\nN/A","non_diegetic_music:\nSoft horns.")
        old["sound"].update(bgm=True,dialogue=["Wait here."])
    old["generation_settings"]=dict(audio=True)
    vid=wb.save_manual(env.art(eid,"prompts")["id"],initial,dict(segments={"G01":old}),"track")["versionId"]
    muted=wb.set_sound(vid,"G01",dict(silent=True),"mute",confirm=True)["versionId"]
    previous=segment(muted)
    changed=submit("只改第2镜",base_version_id=muted,prompt_segments=["G01"])
    saved=segment(changed)
    assert saved["txt"]==previous["txt"].replace("The dog turns.","The dog sits.")
    for key in ("beforeMute","sound","generation_settings"):
        assert saved[key]==previous[key]
    assert audio_sections(saved["txt"])==audio_sections(previous["txt"])
    restored=segment(wb.set_sound(changed,"G01",dict(silent=False),"resume-sound")["versionId"])
    assert restored["txt"]==old["txt"].replace("The dog turns.","The dog sits.")
    assert restored["sound"]==old["sound"] and restored["generation_settings"]==old["generation_settings"]
    assert len(calls)==2 and segment(muted)==previous
    # The director can deliberately change the music while the picture is muted.
    changed_track=segment(wb.set_sound(changed,"G01",dict(bgm=True,music_description="Plucked bass."),
                                       "choose-music")["versionId"])
    assert "Plucked bass." in changed_track["txt"] and "Soft horns." not in changed_track["txt"]
    assert changed_track["sound"]["bgm"] and not changed_track["sound"]["silent"]
    assert changed_track["generation_settings"]["audio"] and "beforeMute" not in changed_track
    assert "The dog sits." in changed_track["txt"] and len(calls)==2
