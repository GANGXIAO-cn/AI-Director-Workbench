import json
from workbench import productionmusic, videoplan
from workbench.videoqueue import VideoQueue
from test_videoqueue import body


def test_sound_without_runninghub(tmp_path, monkeypatch):
    q = VideoQueue(tmp_path)
    ep = dict(scope="full", musicChannel="sound", design_duration_s=11.45, segments=[dict(id="A")],
              workbench=dict(adopted=dict(publish="p"), page=dict(publish=dict(fields=[
                  ["suno-style","","","90 BPM pizzicato"],["suno-exclude","","","vocals"]])),
                  finecut=dict(music="backup",cues=[dict(at="3s",action="pause")])))
    monkeypatch.setattr(videoplan, "material", lambda *_: ({"A":[]}, lambda *_: ep))
    seen = []
    monkeypatch.setattr(productionmusic, "generate", lambda q,j,a: seen.append((j["delivery"],a)))
    q.enqueue_batch("d", [body("A")], whole_episode=True)
    q.dispatch()
    for t in q.running.values():
        t.join(2)
    assert seen == [("d",None)]
    with q.db() as db:
        brief = json.loads(db.execute("SELECT brief FROM soundtrack").fetchone()[0])
    assert brief["channel"]=="sound" and brief["seconds"]==11.5
    assert brief["musicState"]=="backup" and brief["cues"]==ep["workbench"]["finecut"]["cues"]
    assert q.view("d")["music"]["channel"]=="sound"


def test_sound_recovery_uses_accepted_receipt_and_reuses_files(tmp_path,monkeypatch):
    from contextlib import nullcontext
    import pytest
    from workbench import codexsound as sound
    from test_music_listening import track
    spec = dict(style="piano", seconds=3, seed=7, exclude="vocals", cues=[dict(at=1,action="pause")])
    calls = []
    def call(name,args):
        calls.append(name)
        if name=="sound.generate_audio":
            assert "pause" in args["caption"]["description"] and args["seconds"] == 3
            return dict(content=[dict(type="text",text='{"task_id":"original","status":"unknown"}')])
        assert args==dict(task_id="original")
        if len(calls)==2:
            raise OSError("lost status")
        return dict(content=[dict(type="text",text="Task ID: original"),
                             dict(type="resource_link",mimeType="audio/wav"),
                             dict(type="resource_link",mimeType="application/octet-stream")])
    def receive(link,dest):
        if dest.suffix==".wav":
            track(dest,3)
        else:
            dest.write_bytes(b"fixture")
    monkeypatch.setattr(sound,"session",lambda:nullcontext(call))
    monkeypatch.setattr(sound,"_download",receive)
    with pytest.raises(OSError):
        sound.render(tmp_path,spec,lambda _:None)
    for _ in range(2):
        result = sound.render(tmp_path,spec,lambda _:None,attempted=True,task="original")
        assert result.is_file() and result.with_suffix(".dat").is_file()
    assert calls == ["sound.generate_audio","sound.get_audio_result","sound.get_audio_result"]
    with pytest.raises(sound.SoundError, match="内容已变化"):
        sound.render(tmp_path,dict(spec,seconds=5),lambda _:None)
    with pytest.raises(sound.SoundError, match="未知"):
        sound.render(tmp_path/"interrupted",spec,lambda _:None,attempted=True)
    assert len(calls)==3


def test_remake_sound_explicit_only(tmp_path,monkeypatch):
    import time
    from workbench import codexsound, remake
    from test_remake_catalog import seed
    from test_music_listening import track
    store = remake.RemakeStore(tmp_path)
    sid = seed(store,1,segments=[dict(id="S01",duration=3,summary="")],step=4)
    calls = []
    def render(folder, spec, record, **kwargs):
        calls.append(spec)
        folder.mkdir(parents=True)
        record(dict(task="private",submitted=True))
        track(folder/"soundtrack.wav",3)
        return folder/"soundtrack.wav"
    monkeypatch.setattr(codexsound,"render",render)
    assert store.recover_inflight_media()==[] and not calls
    store.generate_bgm(sid,prompt="piano",channel="sound")
    for _ in range(150):
        if not store._sound_workers:
            break
        time.sleep(.02)
    music=store.load(sid)["bgm"]
    assert music["status"]=="done" and music["channel"]=="sound" and not music["useInFinecut"]
    assert len(calls)==1 and calls[0]["seconds"]==3 and calls[0]["style"]=="piano"
    assert store.recover_inflight_media()==[]
    assert store.update_bgm(sid,dict(useInFinecut=True))["bgm"]["useInFinecut"]


def test_channel_default_does_not_replace_episode_choice(tmp_path):
    from helpers import Env
    from workbench.videoprofiles import freeze
    from workbench.db import connect
    wb=Env(tmp_path).wb
    pid=wb.create_project("_template","隔离")["projectId"]
    spec=dict(aspectRatio="9:16",videoChannel="h3",videoProfileId="h3")
    wb.put_setting("music-channel","sound")
    with connect(wb.db_path) as db:
        a=freeze(wb,db,pid,spec)
        b=freeze(wb,db,pid,dict(spec,musicChannel="suno"))
    assert a["musicChannel"]=="sound" and b["musicChannel"]=="suno"
    assert a["videoChannel"]==b["videoChannel"]=="h3"
    wb.put_setting("music-channel","suno")
    with connect(wb.db_path) as db:
        assert freeze(wb,db,pid,a,previous=a)["musicChannel"]=="sound"
        assert freeze(wb,db,pid,spec).get("musicChannel","suno")=="suno"


def test_sound_pause_and_handoff(tmp_path,monkeypatch):
    from workbench import codexsound,music_listening
    from test_music_listening import track
    q=VideoQueue(tmp_path)
    calls=[]
    def render(folder,spec,record,check,stop,**kwargs):
        check()
        calls.append(spec)
        folder.mkdir(parents=True,exist_ok=True)
        record(dict(submitted=True,task="private"))
        track(folder/"soundtrack.wav",3)
        return folder/"soundtrack.wav"
    monkeypatch.setattr(codexsound,"render",render)
    monkeypatch.setattr(music_listening,"_selection",lambda *_:None)
    with q.db() as db:
        db.execute("INSERT INTO soundtrack(delivery,state,brief) VALUES('d','排队中',?)",
                   (json.dumps(dict(channel="sound",segments=[],publish="p",musicState="backup")),))
        db.execute("INSERT INTO episode_control(delivery,paused) VALUES('d',1)")
    q.dispatch()
    assert not calls and not q.running
    q.pause("d",False)
    q.dispatch()
    q.running["d",None].join(3)
    q.dispatch()
    music=q.view("d")["music"]
    assert len(calls)==1 and music["audioReady"] and not music["listened"] and not music["task"]
    inputs=json.loads((q.data/music["handoff"]).read_bytes())
    assert inputs["musicState"]=="backup" and inputs["bgm"]==music["audio"] and not inputs["bgmListened"]
