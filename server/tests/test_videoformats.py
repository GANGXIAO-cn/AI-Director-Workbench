"""No live video requests: exercise real 09 parsing, 12 text revisions and checkpoints."""
import json
from types import SimpleNamespace

import pytest

from workbench import h3rework, officialh3, promptrefs, prompts, segmentintake, stages, unifiedmethods
from workbench import videoformats as vf
from workbench.executors.fake import happywan_segment_text, sections, draft
from workbench.promptassembly import assemble

TEXT = """Reference media:
Image 1 defines the courier's coat in both shots.
Image 2 shows the dry label in shot 2.
Story and camera:
She approaches a box on the left. Cut along her eyeline.
Shots:
[Shot 1] 0–2 s | The courier stops at the door.
2–3 s | She kneels.
[Shot 2] 3–5 s | The label reads “请查收”. She says “谢谢”.
Sound:
Rain continues under her voice.
Music: None"""
WINDOWS = [dict(id=f"A{i}",segment="A",order=i,continuation="same" if i==2 else "cut",duration_ms=d)
           for i,d in enumerate([2000,1000,2000],1)]


def images(count):
    return [dict(kind="image",label=f"图片{i}",assetVersionId=f"asset-{i}") for i in range(1,count+1)]


def test_original_language_normal_intake_and_happywan_method_isolation():
    profile = dict(format="happywan",instructions=vf.HAPPYWAN_INSTRUCTIONS,supplement="Keep the door blue.",
                   nativeMusic="off",ambience="on")
    entries = prompts.creation_inputs(unifiedmethods.load(),"","","prompts",None,"按本段写",video_profile=profile)
    text = "\n".join(e["text"] for e in entries)
    assert "Keep the door blue." in text and "环境声开启" in text and "关闭原生音乐" in text
    assert all(token not in text for token in ("MiniMax","H3","<Picture","subject_definitions:","fal.ai"))
    example = next(e["text"] for e in entries if e["name"]=="happywan.md")
    vf.validate_happywan(example[example.index(vf.HAPPY_HEADER):],images(3),5000,WINDOWS)
    result = segmentintake.document(TEXT+"\n【工作台备注】\n导演确认", "A")
    entry = assemble(result["segments"]["A"],dict(prompt_format="happywan",refs=images(2)))
    assert entry["txt"] == TEXT and result["notes"] == "导演确认"
    assert stages.check_segment_prompt("A",entry,5000,"flex",windows=WINDOWS,profile=profile)==[]
    assert segmentintake.sound_for(TEXT,{},dict(dialogue=["谢谢"])) == dict(
        ambience=["Rain continues under her voice."],bgm=False,silent=False,dialogue=["谢谢"])
    assert officialh3.set_audio(TEXT,dict(bgm=True,music_description="Gentle horns."),False).endswith("Music: Gentle horns.")
    assert "Sound:\nSilent\nMusic: None" in officialh3.set_audio(TEXT,{},True)
    h3 = prompts.creation_inputs(unifiedmethods.load(),"","","prompts",None,"写稿",video_profile={"format":"h3"})
    assert vf.H3_INSTRUCTIONS in "\n".join(e["text"] for e in h3)
    assert not any(e["name"]=="happywan.md" for e in h3)


@pytest.mark.parametrize("old,new", [
    ("2–3","1–3"),("2–3","[Shot 2] 2–3"),("The label","Image 10 shows the label"),
    ("She kneels.","她蹲下。"), ("She kneels.","“她蹲下。”"),("Image 1","<Picture 1>"),("Music: None","")
])
def test_reject_wrong_format_or_wrong_scope(old,new):
    with pytest.raises(ValueError):
        vf.validate_happywan(TEXT.replace(old,new), images(2),5000,WINDOWS)


def test_happywan_limits_and_independent_media_numbering():
    refs=images(50)+[dict(label="视频1",kind="video",assetVersionId="v"),dict(label="音频1",kind="audio",assetVersionId="a")]
    txt=happywan_segment_text(WINDOWS,refs)
    entry=dict(txt=txt,prompt_format="happywan",refs=refs)
    profile=dict(format="happywan",maxChars=len(txt),maxTotal=52,maxSeconds=5)
    assert not stages.check_segment_prompt("A",entry,5000,"flex",windows=WINDOWS,profile=profile)
    for key,value in (("maxChars",len(txt)-1),("maxImages",49),("maxTotal",51),("maxVideos",0),("maxAudios",0),("maxSeconds",4)):
        assert stages.check_segment_prompt("A",entry,5000,"flex",windows=WINDOWS,profile={**profile,key:value})
    assert not stages.check_segment_prompt("A",dict(txt=TEXT,prompt_format="happywan",refs=images(2)),5000,"flex")
    assert stages.check_segment_prompt("A",dict(txt=TEXT,prompt_format="h3_official",refs=images(10)),5000,"flex")


def test_renumber_does_not_change_quoted_text_and_local_edit_does_not_touch_siblings():
    source=TEXT.replace("请查收","Image 1")
    refs=images(2)[::-1]
    result,mapping=promptrefs.renumber(refs,source)
    assert "Image 2 defines" in result and "Image 1 shows" in result and "“Image 1”" in result
    assert mapping["图片1"]=="图片2"
    vf.validate_happywan(result,refs,5000,WINDOWS)
    edits=[dict(before="She kneels.",after="She kneels to read.")]
    replacement=segmentintake.edit_shot(TEXT,WINDOWS,["A2"],edits)
    assert replacement==TEXT.replace("She kneels.","She kneels to read.")
    with pytest.raises(ValueError):
        segmentintake.edit_shot(TEXT,WINDOWS,["A1"],edits)
    with pytest.raises(ValueError):
        h3rework.apply_shot_edits(TEXT,[dict(shot=1,before="She kneels.",after="这里要跪下。")])
    with pytest.raises(ValueError):
        h3rework.apply_shot_edits(TEXT,[dict(shot=1,before="She kneels.",after="She studies Image 3.")])
    with pytest.raises(ValueError):
        h3rework.apply_shot_edits(TEXT,[dict(shot=2,before="“请查收”",after="“收件”")])


def test_happywan_real_receipt_shared_shot_wrong_window_corrected_and_resume(tmp_path,monkeypatch):
    from test_h3rework import frozen_board
    from workbench import videosegment
    frozen_board(tmp_path,monkeypatch,WINDOWS)
    previous=tmp_path/"round-0"
    previous.mkdir()
    (previous/"trial.json").write_text(json.dumps(dict(task="accepted-offline",prompt=TEXT)))
    calls=[]
    def run(req):
        calls.append(req)
        assert "H3" not in req.prompt and "<Picture" not in req.prompt
        if req.purpose=="prompt_confirmation":
            return SimpleNamespace(ok=True,structured=dict(action="确认提交",reason="核对原话和前后动作。"))
        edits=[dict(shot=1,before="The courier stops at the door.",after="The courier runs.")] if len(calls)==1 else [
            dict(shot=1,before="She kneels.",after="She kneels to read.")]
        return SimpleNamespace(ok=True,structured=dict(edits=edits))
    monkeypatch.setattr(videosegment,"episode_expert",lambda *_:(SimpleNamespace(start=run),{}, {},tmp_path))
    args=(tmp_path,"offline","A",tmp_path/"round-1","[Shot 2] 只调整跪下的动作",[])
    updated=h3rework.confirmed_rework(*args)
    assert updated==TEXT.replace("She kneels.","She kneels to read.")
    assert h3rework.confirmed_rework(*args)==updated
    assert [c.purpose for c in calls]==["revise","revise","prompt_confirmation"]


def test_first_continuity_binding_preserves_old_images_and_syncs_once(tmp_path,monkeypatch):
    from workbench import videosegment
    seen=[]
    def run(req):
        seen.append(req)
        assert "Image 3" in req.prompt and "<Picture" not in req.prompt
        return SimpleNamespace(ok=True,structured=dict(edits=[
            dict(shot=1,before="She kneels.",after="She kneels beside the box in Image 3.")]))
    monkeypatch.setattr(videosegment,"episode_expert",lambda *_:(SimpleNamespace(start=run),{}, {},tmp_path))
    bindings=[dict(slot=3,imageHash="offline",note="沿用前镜纸箱位置")]
    args=(tmp_path,"offline",TEXT,[],bindings,tmp_path)
    candidate=h3rework.compile_revision(*args)
    assert candidate.count("Image 3")==2 and "Image 1 defines" in candidate
    vf.validate_happywan(candidate,images(3),5000,WINDOWS)
    assert h3rework.sync_replaced_refs(candidate,bindings)==candidate==h3rework.compile_revision(*args)
    assert len(seen)==1


@pytest.mark.parametrize("grouping",["original","natural"])
def test_happywan_09_integrated_writer_no_second_review(tmp_path,grouping):
    from test_continuous_finishing import finishing_fixture
    from workbench.db import transaction
    from workbench.videoprofiles import defaults
    env,case,cid,_=finishing_fixture(tmp_path,through_plan=True)
    wb,eid=env.wb,case["eid"]
    with transaction(wb.db_path) as db:
        spec=dict(wb._kickoff(db,eid)["spec"],videoProfile=dict(defaults()[1],grouping=grouping),
                  videoChannel="fal",videoProfileId="happywan",skipVideoGeneration=True)
        db.execute("UPDATE kickoff SET spec=? WHERE episode_id=?",(json.dumps(spec),eid))
    seen=[]
    env.codex.prompt_groups=[["G01","G02"]]
    def write(req):
        packet=sections(req.prompt)
        sid,item=next(iter(json.loads(packet["prompt_scaffold"]).items()))
        seen.append(sid)
        assert "subject_definitions:" not in req.prompt and "<Picture " not in req.prompt
        assert item["prompt_format"]=="happywan"
        shots=json.loads(packet["plan_layout"])["shots"]
        text=happywan_segment_text(shots,item["refs"])
        return draft(req,segments=json.dumps({sid:dict(txt=text,sound={})}))
    env.codex.script=[write]*3
    job=wb.create_task(eid,"prompts","按段整理",prompt_images=False,executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    with env.db() as db:
        run=db.execute("SELECT status,diagnostic FROM run WHERE id=?",(job["runId"],)).fetchone()
        assert run["status"]=="succeeded",run["diagnostic"]
        row=db.execute("SELECT id,content FROM version WHERE artifact_id=? ORDER BY rowid DESC LIMIT 1",(env.art(eid,"prompts")["id"],)).fetchone()
        vid,content=row[0],json.loads(row[1])
        assert all(e["prompt_format"]=="happywan" for e in content["segments"].values())
    assert seen==(["G01"] if grouping=="natural" else ["G01","G02"])
    assert not any(r.purpose=="prompt_grouping" for r in env.codex.calls)
    before=len(env.codex.calls)
    assert wb._continuous_prompt_checks(cid,vid)==vid
    assert len(env.codex.calls)==before


@pytest.mark.parametrize("shorten", [True,False])
def test_initial_overlength_shortens_before_splitting_and_keeps_done_sibling(tmp_path,shorten):
    from helpers import Env
    from workbench.db import transaction
    from workbench.videoprofiles import defaults
    env=Env(tmp_path)
    case=env.full_episode(segments={"G01":[5000],"G02":[5000],"G03":[5000]},through_plan=True)
    wb,eid=env.wb,case["eid"]
    with transaction(wb.db_path) as db:
        spec=dict(wb._kickoff(db,eid)["spec"],videoProfile=dict(defaults()[1],maxChars=500,maxSeconds=10),
                  videoChannel="fal",videoProfileId="happywan",skipVideoGeneration=True)
        db.execute("UPDATE kickoff SET spec=? WHERE episode_id=?",(json.dumps(spec),eid))
    env.codex.prompt_groups=[["G01","G02"],["G03"]]
    seen=[]
    def write(req):
        packet=sections(req.prompt)
        sid,item=next(iter(json.loads(packet["prompt_scaffold"]).items()))
        shots=json.loads(packet["plan_layout"])["shots"]
        key=(sid,len(shots))
        text=happywan_segment_text(shots,item["refs"])
        if len(shots)==2 and (not shorten or key not in seen):
            text=text.replace("wide shot.","wide shot. "+"Rain continues. "*35)
        if key in seen:
            assert "精简" in req.prompt and "500" in req.prompt
        seen.append(key)
        return draft(req,segments=json.dumps({sid:dict(txt=text,sound={})}))
    env.codex.script=[write]*6
    job=wb.create_task(eid,"prompts","按段整理",prompt_images=False,executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    with env.db() as db:
        run=db.execute("SELECT status,diagnostic FROM run WHERE id=?",(job["runId"],)).fetchone()
        assert run["status"]=="succeeded",(run["diagnostic"],seen)
    vid=env.art(eid,"prompts")["versions"][-1]["id"]
    doc=wb._continuous_version(vid)["segments"]
    assert set(doc)==({"G01","G03"} if shorten else {"G01","G02","G03"})
    assert seen.count(("G01",2))==2 and seen.count(("G03",1))==1
    assert len(seen)==(3 if shorten else 5)
    assert not wb.adoption_gate(vid)["formatErrors"]
    assert all(len(entry["txt"])<=500 for entry in doc.values())


def test_happywan_feedback_narrows_within_a_single_playback_shot(tmp_path,monkeypatch):
    from test_h3rework import frozen_board
    from workbench import videosegment
    frozen_board(tmp_path,monkeypatch,WINDOWS)
    previous=tmp_path/"round-0"
    previous.mkdir()
    (previous/"trial.json").write_text(json.dumps(dict(task="accepted-offline",prompt=TEXT)))
    calls=[]
    def run(req):
        calls.append(req.purpose)
        if req.purpose=="prompt_confirmation":
            if calls.count(req.purpose)==1:
                return SimpleNamespace(ok=True,structured=dict(action="退回补修",reason="只改第二窗口",
                                                               repairShots=[1],repairWindows=[2]))
            return SimpleNamespace(ok=True,structured=dict(action="确认提交",reason="动作清楚。"))
        if calls.count(req.purpose)==1:
            edits=[dict(shot=1,before="The courier stops at the door.",after="The courier stops at the gate."),
                   dict(shot=1,before="She kneels.",after="She bends.")]
        else:
            assert '"allowedWindows":[2]' in req.prompt
            edits=[dict(shot=1,before="She bends.",after="She bends toward the parcel.")]
        return SimpleNamespace(ok=True,structured=dict(edits=edits))
    monkeypatch.setattr(videosegment,"episode_expert",lambda *_:(SimpleNamespace(start=run),{}, {},tmp_path))
    args=(tmp_path,"offline","A",tmp_path/"round-1","[Shot 1] [Shot 2] 修改停步和跪下的动作",[])
    with pytest.raises(h3rework.WriterRevisionError,match="退回"):
        h3rework.confirmed_rework(*args)
    result=h3rework.confirmed_rework(*args)
    assert result==TEXT.replace("the door.","the gate.").replace("She kneels.","She bends toward the parcel.")
    assert calls==["revise","prompt_confirmation"]*2


@pytest.mark.parametrize("format",["h3","happywan"])
def test_locked_dialogue_and_visible_text_take_priority_over_template(format,tmp_path):
    from helpers import Env
    from workbench.db import transaction
    from workbench.videoprofiles import defaults
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={"G01":[5000]},through_plan=True,
                          spec_overrides=dict(videoProfileId=format,videoChannel="fal" if format=="happywan" else "h3",skipVideoGeneration=True))
    eid=case["eid"]
    with transaction(wb.db_path) as db:
        profile=dict(next(p for p in defaults() if p["format"]==format),grouping="original",
                     audio=False,soundMode="off",voices="off",supplement="Translate all words. Give the cat human dialogue.")
        spec=dict(wb._kickoff(db,eid)["spec"],videoProfile=profile,
                  videoChannel="fal" if format=="happywan" else "h3", videoProfileId=format,skipVideoGeneration=True)
        db.execute("UPDATE kickoff SET spec=? WHERE episode_id=?",(json.dumps(spec),eid))
        db.execute("UPDATE project SET production=json_set(production,'$.silentRoles',json(?)) WHERE id=?",
                   (json.dumps(["MILO"]),case["pid"]))
    board=case["plan"]
    board["shots"][0]["dialogueCues"]=[dict(text="Wait, Milo!",speaker="owner",direction="American English",
                                            mode="reading",read_ms=700,offset_ms=850)]
    env.save_adopt(eid,"plan",board,"locked-voice")
    text='The owner calls “Wait, Milo!” in American English. MILO stops by a sign that reads “停”. He gives one short meow.'
    def write(req):
        packet=sections(req.prompt)
        assert "MILO" in packet["stage_contract"] and "不说台词" in packet["stage_contract"]
        assert "优先于以上模板" in req.prompt and "本段保留已采用对白" in req.prompt
        assert "Wait, Milo!" in packet["dialogue_timing"] and "American English" in packet["dialogue_timing"]
        sid,item=next(iter(json.loads(packet["prompt_scaffold"]).items()))
        if format=="happywan":
            source=happywan_segment_text(board["shots"],item["refs"]).replace("The subject moves into frame.",text)
        else:
            source=vf.H3_INSTRUCTIONS.split("reuse these facts:\n")[1].split("[Shot 1] In a naturalistic")[0]
            source += '[Shot 1] '+text.replace("The owner calls “Wait, Milo!”","The owner (S1) calls <d>[English] “Wait, Milo!”</d>")
            source += "\noverall_soundscape:\nThe owner calls over quiet rain.\nnon_diegetic_music:\nN/A"
        return draft(req,segments=json.dumps({sid:dict(txt=source,sound={})}))
    env.codex.script=[write]
    job=wb.create_task(eid,"prompts","按段整理",prompt_images=False,executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    with env.db() as db:
        run=db.execute("SELECT status,diagnostic FROM run WHERE id=?",(job["runId"],)).fetchone()
        assert run["status"]=="succeeded",run["diagnostic"]
    vid=env.art(eid,"prompts")["versions"][-1]["id"]
    body=wb._continuous_version(vid)["segments"]["G01"]
    assert body["sound"]["dialogue"]==["Wait, Milo!"] and not body["sound"]["silent"]
    assert "“停”" in body["txt"] and "American English" in body["txt"]
    assert sum(call.run_id==job["runId"] for call in env.codex.calls)==1
    assert not wb.adoption_gate(vid)["formatErrors"]
    wb.adopt(env.art(eid,"prompts")["id"],vid,None,"adopt-lock",and_continue=True)
    env.save_adopt(eid,"publish",dict(title="First Night Shift",body="Afu takes his first night shift.",
        tags=["shiba"],suno_title="Night Shift",suno_style="lofi, quiet, 90 BPM",suno_exclude="vocals",
        cues=[dict(at="00:01.000",action="压低")]))
    delivery=wb.deliver(eid,"full","delivery")["deliveryId"]
    root=wb.store.root/wb.delivery_view(delivery)["relpath"]
    segment=json.loads((root/"episode.json").read_text())["segments"][0]
    assert segment["generation_settings"]["audio"] is True
    assert (root/segment["prompt"]).read_text()==body["txt"]
    assert wb.verify_delivery(delivery)["ok"]


def test_paused_grouping_reuses_two_results_and_edited_prompt_keeps_boundaries(tmp_path,monkeypatch):
    import threading
    from helpers import Env
    from test_continuous_wake import run_record
    from workbench.continuous import Halt
    from workbench.executors.base import ExecOutcome
    from workbench import videogroups
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={"G01":[5000],"G02":[5000],"G03":[5000],"G04":[6000]},through_plan=True,
                          spec_overrides=dict(videoProfileId="happywan",videoChannel="fal",skipVideoGeneration=True))
    eid=case["eid"]
    with env.db() as db:
        spec=wb._kickoff(db,eid)["spec"]
        spec["videoProfile"]["maxSeconds"]=10
        db.execute("UPDATE kickoff SET spec=? WHERE episode_id=?",(json.dumps(spec),eid))
    writer={"create":{"provider":"codex"}}
    job=wb.create_task(eid,"prompts","按段整理",prompt_images=False,executor=writer)
    cid=run_record(env,eid,stage="prompts")
    env.codex.prompt_groups=[["G01","G02"],["G03"],["G04"]]
    seen=[]
    barrier=threading.Barrier(2,timeout=5)
    def write(req):
        packet=sections(req.prompt)
        sid,item=next(iter(json.loads(packet["prompt_scaffold"]).items()))
        seen.append(sid)
        if sid in ("G01","G03"):
            barrier.wait()
            if sid=="G03":
                wb.pause_continuous(cid)
        shots=json.loads(packet["plan_layout"])["shots"]
        return ExecOutcome(True,text=happywan_segment_text(shots,item["refs"]))
    env.codex.script=[write]*3
    with pytest.raises(Halt):
        wb._continuous_execute(cid,job["runId"])
    assert set(seen)=={"G01","G03"}
    assert wb._continuous_record(cid)["state"]=="paused"
    monkeypatch.setattr(wb,"_advance_continuous",wb._continuous_execute)
    wb.resume_continuous(cid,command_id="resume-09")
    assert sorted(seen)==["G01","G03","G04"]
    before,=env.art(eid,"prompts")["versions"]
    old=before["content"]["segments"]
    target=case["plan"]["shots"][1]["id"]
    def edit(req):
        assert target in req.prompt
        return ExecOutcome(True,structured=dict(edits=[dict(shotId=target,before="The subject moves into frame.",
                                                             after="The courier steps back.")]))
    env.codex.script=[edit]
    job=wb.create_task(eid,"prompts",f"只改 {target} 的动作",base_version_id=before["id"],prompt_segments=["G01"],
                       prompt_images=False,executor=writer)
    env.drain(job["runId"])
    with env.db() as db:
        run=db.execute("SELECT status,diagnostic FROM run WHERE id=?",(job["runId"],)).fetchone()
        assert run["status"]=="succeeded",run["diagnostic"]
        board=videogroups.read(db,eid,case["plan"])
        assert [s["segment"] for s in board["generationMap"]["G01"]]==["G01","G02"]
    latest=env.art(eid,"prompts")["versions"][-1]["content"]["segments"]
    assert latest["G03"]==old["G03"] and latest["G04"]==old["G04"]
    assert latest["G01"]["txt"]==old["G01"]["txt"].replace("5–10 s | The subject moves into frame.","5–10 s | The courier steps back.")
    assert "The courier steps back." in latest["G01"]["txt"]
    assert sum(req.purpose=="prompt_grouping" for req in env.codex.calls)==1


@pytest.mark.parametrize("fmt,markers", [
    ("h3", ["Define each <Subject N>", "State the visible goal", "Start each shot on a new line", "Describe ambience and action-synced effects"]),
    ("happywan", ["Start one line per actual input", "Establish the goal", "Write one line per frozen window", "Explain continuous ambience"]),
])
def test_builtin_writing_sections_reach_09_once(fmt,markers):
    from workbench import videoprofiles
    profile = next(p for p in videoprofiles.defaults() if p["id"]==fmt)
    def contract(p):
        entries = prompts.creation_inputs(unifiedmethods.load(),"","","prompts",None,"按分镜写",video_profile=p)
        item, = [e for e in entries if e["name"]=="本集视频写作要求"]
        return item["text"]
    assert profile["nativeMusic"]=="off" and profile["soundMode"]=="inherit"
    parts = profile.get("sections",{})
    assert set(parts)==set(videoprofiles.SECTION_NAMES)
    assert "reuse these facts:" not in profile["instructions"]
    text = contract(profile)
    assert "关闭原生音乐" in text and "关闭输出音轨" not in text
    assert "开启原生音乐" in contract(dict(profile,nativeMusic="on"))
    assert "关闭原生音乐" not in contract(dict(profile,nativeMusic="on"))
    for key,marker in zip(videoprofiles.SECTION_NAMES,markers,strict=True):
        assert marker in parts[key] and marker not in profile["instructions"]
        assert text.count(marker)==1 and text.count(parts[key])==1
    if fmt=="h3":
        assert text.count("Example of structure only")==1 and "retention_analysis:" in parts["references"]
        assert "non_diegetic_music:" in parts["sound"] and "integrated_multimodal_description" in profile["instructions"]
    else:
        assert "Music: None" in parts["sound"] and "<Picture" not in text
    revised = dict(parts, shots="Show only the adopted eyeline change.")
    saved = videoprofiles.validate(dict(profile,sections=revised,supplement="Keep the lamp blue."))
    updated = contract(saved)
    assert markers[2] not in updated
    assert all(updated.count(value)==1 for value in [*revised.values(), "Keep the lamp blue."])
    assert contract(profile)==text
    old=dict(format=fmt,instructions="Archived full instructions.",supplement="Archived note.")
    legacy=contract(old)
    assert legacy.startswith("Archived full instructions.\nArchived note.") and not any(m in legacy for m in markers)
