"""The director owns both choices. Exercise real writing, adoption and export."""
import json
import pytest
from helpers import Env
from types import SimpleNamespace
from test_h3online import online_graph
from test_videochannels import account, clip, network, Network
from workbench import h3rework, videochannels
from workbench.videoqueue import VideoQueue
from workbench import videoformats, videogroups, videoprofiles, videosegment
from workbench.executors.fake import directed


def test_free_template_without_accounts_and_writing_sections(tmp_path, monkeypatch):
    env = Env(tmp_path)
    wb = env.wb
    pid, _ = env.new_episode()
    def forbidden(*args):
        pytest.fail("Template editing and manual delivery must not read connection settings")
    monkeypatch.setattr(videoprofiles, "options", forbidden)
    templates = wb.video_profiles(pid, templates_only=True)
    assert "channels" not in templates
    sections = {key: f"Original instruction for {key}" for key in videoprofiles.SECTION_NAMES}
    source = dict(templates["profiles"][1], name="Custom", sections=sections, maxSeconds=23)
    source.pop("id")
    wb.save_video_profile(pid, source, "create-template")
    saved = wb.video_profiles(pid, templates_only=True)["profiles"][-1]
    with env.db() as db:
        spec = videoprofiles.freeze(wb, db, pid, dict(videoChannel="none", skipVideoGeneration=True,
                                                      videoProfileId=saved["id"], aspectRatio="2:3"))
    assert spec["videoChannel"] == "none" and spec["videoModel"] is None
    assert spec["videoProfile"]["maxSeconds"] == 23
    assert all(v in videoformats.writing_contract(spec["videoProfile"]) for v in sections.values())


def test_minimum_requires_earlier_cut_without_crossing_writers_boundary():
    layout = [dict(id=str(i), duration_ms=s*1000, strategy="normal") for i,s in enumerate([7,6,5,5,10])]
    scaffold = {s["id"]:dict(refs=[]) for s in layout}
    profile = dict(minSeconds=10,maxSeconds=18)
    result = videogroups.capacity([["0","1","2","3"],["4"]],layout,scaffold,profile)
    assert result == [["0","1"],["2","3"],["4"]]
    videogroups.validate_minimum(result,layout,profile)


@pytest.mark.parametrize("fmt,cid", [("happywan","h3"),("h3","fal"),("happywan","none")])
def test_cross_choice_through_delivery(tmp_path, fmt, cid, monkeypatch, online_graph):
    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments={"G01":[5000]}, through_plan=True,
        spec_overrides=dict(videoChannel=cid, videoProfileId=fmt, skipVideoGeneration=cid=="none"))
    eid = case["eid"]
    env.codex.script = [lambda r:directed(r,"codex")]
    job = wb.create_task(eid,"prompts","按段整理",prompt_images=False,executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    art = env.art(eid,"prompts")
    vid = art["versions"][-1]["id"]
    wb.adopt(art["id"],vid,None,"adopt-prompt",and_continue=True)
    env.save_adopt(eid,"publish",dict(title="First Night Shift",body="Afu takes his first night shift.",
        tags=["shiba"],suno_title="Night Shift",suno_style="lofi, quiet, 90 BPM",suno_exclude="vocals",
        cues=[dict(at="00:01.000",action="压低")]))
    did = wb.deliver(eid,"full","d")["deliveryId"]
    assert wb.verify_delivery(did)["ok"]
    root = wb.store.root / wb.delivery_view(did)["relpath"]
    episode = json.loads((root/"episode.json").read_bytes())
    page = (root/"00_图文对照.html").read_text()
    expected = {"fal":"送入 HappyWan。", "h3":"送入 H3。", "none":"本集不生成视频。"}
    assert expected[cid] in page
    if cid != "h3":
        assert "送入 H3。" not in page
    assert episode["videoProfile"]["format"] == fmt and episode["videoChannel"] == cid
    assert episode["videoProfile"]["nativeMusic"]=="off"
    assert episode["segments"][0]["generation_settings"]["audio"] is True
    text=(root/episode["segments"][0]["prompt"]).read_text()
    assert text.rstrip().endswith("Music: None" if fmt=="happywan" else "non_diegetic_music: N/A")
    assert "Footsteps" in text
    if cid == "none":
        with pytest.raises(ValueError,match="不生成视频"):
            videosegment.load_segment(wb.store.root,did,"G01")
        return
    seg, assets, inputs = videosegment.load_segment(wb.store.root,did,"G01")
    assert seg["prompt"].strip() == (root/episode["segments"][0]["prompt"]).read_text().strip()
    assert assets and inputs

    monkeypatch.setenv("ADW_ENV_FILE",str(tmp_path/".simulated-env"))
    monkeypatch.delenv("FAL_KEY",raising=False)
    queue = VideoQueue(wb.store.root)
    net = Network(clip(tmp_path/"offline.mp4",5))
    network(monkeypatch,net)
    out = queue.directory(did,"G01",0)
    if cid=="fal":
        videochannels.save(queue,dict(id="fal",key="simulated-a"))
        who = account(queue)
    else:
        assert wb.package_preview(did,["G01"])["segments"][0]["params"]["duration"]==5
        class Hub:
            def __init__(self,*args): pass
            def graph(self,workflow): return online_graph
            def upload(self,name,raw): return "uploaded/"+name
            def submit(self,workflow,nodes,instance):
                net.body.append(nodes)
                return dict(code=0,data=dict(taskId="isolated-h3"))
        monkeypatch.setattr(videosegment,"RunningHub",Hub)
        monkeypatch.setattr(videosegment,"_receive_submitted",lambda *args:None)
        who = dict(key="mock",site="https://simulated.invalid")
        too_long = dict(seg,params=dict(seg["params"],duration=23))
        with pytest.raises(ValueError,match="5–15"):
            videosegment.generate(wb.store.root,did,"G01",out,who,workflow="mock",prepared=(too_long,assets,inputs))
        assert not net.body and not (out/"trial.json").exists()
    with queue.db() as db:
        videochannels.bind(queue,db,did,episode)
        assert db.execute("SELECT channel FROM video_route WHERE delivery=?",(did,)).fetchone()[0]==cid
    prepared, bindings = videosegment.prepare(wb.store.root,did,"G01",[],{},out)
    assert not bindings
    videosegment.generate(wb.store.root,did,"G01",out,who,workflow="mock",
        prepared=prepared,stop=SimpleNamespace(wait=lambda _:False),workbench_video=True)
    receipt=json.loads((out/"trial.json").read_bytes())
    assert len(net.body)==1
    assert h3rework.submitted_prompt(receipt)==seg["prompt"]
    if cid=="fal":
        assert net.body[0]["prompt"]==seg["prompt"] and receipt["status"]=="downloaded"
    else:
        assert net.body[0]==receipt["nodeInfoList"] and receipt["task"]=="isolated-h3"


def test_route_change_keeps_the_original_template_snapshot(tmp_path):
    from workbench.videoprofiles import defaults
    env=Env(tmp_path)
    wb=env.wb
    pid,_=env.new_episode()
    template=wb.save_video_profile(pid,dict(defaults()[1],id="",name="original",maxSeconds=23),"t")
    _,eid=env.new_episode(project_id=pid,code="E02",spec_overrides={"videoChannel":"fal","videoProfileId":template["id"]})
    def snapshot():
        return wb.episode_view(eid)["kickoff"]["spec"]
    saved=snapshot()
    wb.save_video_profile(pid,dict(template,maxSeconds=12,name="new"),"t2")
    wb.episode_spec_change(eid,"videoSelection",dict(videoChannel="h3",videoProfileId=template["id"]),"route",confirm=True)
    assert snapshot()["videoChannel"]=="h3"
    assert snapshot()["videoProfile"]==saved["videoProfile"]

    wb.episode_spec_change(eid,"videoSelection",dict(videoProfileId="h3"),"template",confirm=True)
    assert snapshot()["videoChannel"]=="h3" and snapshot()["videoProfileId"]=="h3"
    wb.episode_spec_change(eid,"videoSelection",dict(videoChannel="fal"),"route-only",confirm=True)
    assert snapshot()["videoChannel"]=="fal" and snapshot()["videoProfileId"]=="h3"
