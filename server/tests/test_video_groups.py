import json
import pytest
from helpers import Env, saved_video_groups
from workbench.videogroups import capacity, project
from workbench.specs import creative_spec
from workbench.errors import Rejected
from workbench.executors.fake import directed


def test_happywan_unique_minimum_at_44_seconds(tmp_path):
    """E64 timing and reference overlap, with synthetic images and an offline writer."""
    from workbench import timeline
    env = Env(tmp_path)
    wb = env.wb
    seconds = [[2,2,2,2,2], [2,2,2,1,1], [1,2,2,3], [2,2,3], [2,2,3,1,1,2],
               [2,2,2,2,3], [2,1,1,2,2], [2,2,2,1], [1,2,1,1], [2,2,2]]
    segments = {f"G{i:02}":[s*1000 for s in part] for i,part in enumerate(seconds,1)}
    refs = [range(9), range(9), [0,1,2,4,6,7,8,9], [0,1,2,4,7,8,9], [0,1,2,7,8,10],
            [0,1,2,4,7,8,10], [0,1,2,11,4,7,8,12,13], [0,1,2,11,4,7,8,12,13],
            [0,1,2,4,7,13,14], [0,1,14]]
    case = env.full_episode(segments=segments, through_plan=True,
        spec_overrides=dict(videoProfileId="happywan",videoChannel="none",skipVideoGeneration=True))
    eid = case["eid"]
    original = timeline.layout(case["plan"])
    for i in range(15):
        image = case["img"] if not i else env.image(case["pid"],eid,name=f"参考{i}",category="scene",rgb=(10,20+i,30))
        shots = [s["shots"][0] for s,used in zip(original["segments"],refs) if i in used]
        wb.mark_image(eid,image["versionId"],"required",shots,command_id=f"ref-{i}")
    ids = list(segments)
    env.codex.prompt_groups = [[k] for k in ids[:6]] + [ids[6:8],ids[8:]]
    env.codex.script = [lambda req:directed(req,"codex")]*8
    job = wb.create_task(eid,"prompts","按本集模板起草",prompt_images=True,executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    calls = [r for r in env.codex.calls if r.run_id==job["runId"]]
    with env.db() as db:
        run = db.execute("SELECT status,diagnostic FROM run WHERE id=?",(job["runId"],)).fetchone()
        assert run["status"]=="succeeded", run["diagnostic"]
        assert wb._adopted_plan(db,eid)==case["plan"]
    art = env.art(eid,"prompts")
    version, = art["versions"]
    assert list(version["content"]["segments"])==["G01","G06"]
    assert [r.purpose for r in calls]==["create","create"]
    assert [len(r.images) for r in calls]==[11,11]
    wb.adopt(art["id"],version["id"],None,"adopt-prompt",and_continue=True)
    projected = wb.episode_view(eid)["generationPlan"]
    assert [(s["duration_ms"],len(s["shots"])) for s in timeline.layout(projected)["segments"]]==[(44000,23),(37000,21)]
    assert [s["id"] for s in projected["shots"]]==list(original["shots"])
    assert [s["duration_ms"] for s in projected["shots"]]==[s["duration_ms"] for s in case["plan"]["shots"]]
    env.save_adopt(eid,"publish",dict(title="First Night Shift",body="Afu takes his first night shift.",
        tags=["shiba"],suno_title="Night Shift",suno_style="lofi, quiet, 90 BPM",suno_exclude="vocals",
        cues=[dict(at="00:10.000",action="压低")]))
    did = wb.deliver(eid,"full","e64-full")["deliveryId"]
    assert wb.verify_delivery(did)["ok"]
    data = json.loads((wb.store.root/wb.delivery_view(did)["relpath"]/"episode.json").read_bytes())
    assert data["generationOrder"]==["G01","G06"] and data["design_duration_s"]==81
    assert [part["segment"] for s in data["segments"] for part in s["sources"]]==ids


@pytest.mark.parametrize("limit,fragmented",[(45,False),(23,False),(23,True)])
def test_natural_writing_and_delivery(tmp_path,limit,fragmented):
    from workbench.db import transaction
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={"G01":[4000,3000],"G02":[7000],"G03":[9000],"G04":[8000]},
                          through_plan=True,spec_overrides=dict(videoProfileId="happywan",videoChannel="fal",skipVideoGeneration=True))
    eid=case["eid"]
    if limit==23:
        with transaction(wb.db_path) as db:
            spec = wb._kickoff(db,eid)["spec"]
            spec["videoProfile"]["maxSeconds"]=limit
            db.execute("UPDATE kickoff SET spec=? WHERE episode_id=?",(json.dumps(spec),eid))
    env.codex.prompt_groups=[["G01","G02","G03"],["G04"]]
    if fragmented:
        env.codex.prompt_groups=[[f"G{i:02}"] for i in range(1,5)]
    env.codex.script=[lambda r:directed(r,"codex")]*2
    job=wb.create_task(eid,"prompts","按段整理",prompt_images=False,executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    with env.db() as db:
        run=dict(db.execute("SELECT * FROM run WHERE id=?",(job["runId"],)).fetchone())
        assert run["status"]=="succeeded",str(run)[-1200:]
        assert wb._adopted_plan(db,eid)==case["plan"]
    art=env.art(eid,"prompts")
    vid=art["versions"][-1]["id"]
    doc=wb._continuous_version(vid)
    expected=["G01","G04"] if limit==23 else ["G01"]
    assert list(doc["segments"])==expected
    first=min(limit,31)
    assert f"{first} s" in doc["segments"]["G01"]["txt"]
    assert not wb.adoption_gate(vid)["formatErrors"]
    wb.adopt(art["id"],vid,None,"adopt-prompt",and_continue=True)
    env.save_adopt(eid,"publish",dict(title="First Night Shift",body="Afu takes his first night shift.",
        tags=["shiba"],suno_title="Night Shift",suno_style="lofi, quiet, 90 BPM",suno_exclude="vocals",
        cues=[dict(at="00:10.000",action="压低")]))
    for scope,selected in [("trial",["G01"]),("full",None)]:
        problems,ctx=wb.delivery_problems(eid,scope,selected)
        assert not problems
        result=wb.deliver(eid,scope,"d-"+scope,segments=selected)
        did=result["deliveryId"]
        assert wb.verify_delivery(did)["ok"]
        data=json.loads((wb.store.root/wb.delivery_view(did)["relpath"]/"episode.json").read_bytes())
        assert data["generationOrder"]==expected
        assert data["segments"][0]["duration_s"]==first
        assert data["design_duration_s"]==(first if selected else 31)
        assert data["segments"][0]["sources"][1]["startMs"]==7000
        assert data["segments"][0]["prompt_format"]=="happywan"
        assert data["videoChannel"]=="fal"
    assert sum(r.purpose=="prompt_grouping" for r in env.codex.calls)==int(limit==23)


def test_minimum_groups_respect_capacity_and_only_reachable_ties():
    from workbench.videogroups import minimum_groups
    slots=[dict(id=k,duration_ms=d*1000,strategy="flex") for k,d in zip("ABCD",[7,6,5,5])]
    refs={k:dict(refs=[dict(assetVersionId=x,kind="image") for x in names])
          for k,names in zip("ABCD",["ab","bc","cd","de"])}
    profile=dict(minSeconds=10,maxSeconds=18,maxImages=5,maxTotal=5)
    pairs=[["A","B"],["C","D"]]
    assert minimum_groups(slots,refs,profile)==(pairs,{"A":["B"],"C":["D"]})
    profile.update(minSeconds=5,maxSeconds=45)
    assert minimum_groups(slots,refs,profile)[0]==[list("ABCD")]
    assert minimum_groups(slots,refs,dict(profile,maxImages=3))[0]==pairs
    assert minimum_groups(slots,refs,dict(profile,maxTotal=3))[0]==pairs
    slots[1]["strategy"]="grid"
    assert minimum_groups(slots,refs,profile)[0]==[["A"],["B"],["C","D"]]
    with pytest.raises(Rejected,match="最短时长"):
        minimum_groups(slots,refs,dict(profile,minSeconds=10))
    with pytest.raises(Rejected,match="上限"):
        minimum_groups(slots,refs,dict(profile,maxImages=1))


def test_legacy_project_format_only_adapted_for_happywan():
    from workbench import segmentwriting, unifiedmethods
    pack=unifiedmethods.load()
    assert "当前目标是H3" not in pack["texts"]["unified_rules"]
    assert "H3 打包" not in pack["texts"]["script_contract"]
    original="## 官方 H3 英文稿\n保留蓝色围裙。\n## readable_v3声音完整性\n角色无对白。"
    entries=[dict(role="project_method",name="项目要求",text=original)]
    def text(fmt):
        return segmentwriting.scoped_entries(entries,"G01",dict(refs=[],prompt_format=fmt),{})[0]["text"]
    happy=text("happywan")
    assert "H3" not in happy and "readable_v3" not in happy and "HappyWan" in happy
    assert "保留蓝色围裙。" in happy and "角色无对白。" in happy
    assert text("h3_official")==original and entries[0]["text"]==original


def test_freeze_video_presets_and_creative_isolation(tmp_path):
    from workbench.videoprofiles import defaults
    env=Env(tmp_path)
    wb=env.wb
    pid,legacy=env.new_episode()
    base=wb.episode_view(legacy)["kickoff"]["spec"]
    template=dict(defaults()[1],id="",name="连续动作",maxSeconds=75,maxImages=None,maxVideos=0,maxTotal=18)
    custom=wb.save_video_profile(pid,template,"custom")
    assert [p["id"] for p in wb.video_profiles(pid)["profiles"]]==["h3","happywan",custom["id"]]
    other=wb.create_project("_template","独立项目")["projectId"]
    assert len(wb.video_profiles(other)["profiles"])==2
    selected=dict(videoChannel="fal",videoProfileId=custom["id"])
    with pytest.raises(Rejected):
        wb.update_preset(other,selected,"foreign")
    wb.update_preset(pid,selected,"preset")
    _,first=env.new_episode(project_id=pid,code="E02",spec_overrides={"skipVideoGeneration":True})
    def spec(eid):
        return wb.episode_view(eid)["kickoff"]["spec"]
    saved=spec(first)
    assert creative_spec(saved)==base and spec(legacy)==base
    assert saved["videoProfile"]["maxSeconds"]==45 and saved["videoProfile"]["limits"]["maxSeconds"]==75
    assert saved["videoProfile"]["maxImages"]==50 and saved["videoProfile"]["maxVideos"]==0
    assert spec(legacy)==base and saved["skipVideoGeneration"]
    wb.save_video_profile(pid,dict(custom,name="改名",maxSeconds=23),"edited")
    _,second=env.new_episode(project_id=pid,code="E03")
    assert spec(second)["videoProfile"]["maxSeconds"]==23 and spec(first)==saved
    assert not spec(second).get("skipVideoGeneration")
    wb.episode_spec_change(second,"videoSelection",dict(videoChannel="h3",videoProfileId="h3"),"change",confirm=True)
    assert spec(second)["videoProfile"]["format"]=="h3" and creative_spec(spec(second))==base
    assert not wb.impacts(second)
    with pytest.raises(Rejected):
        wb.episode_spec_change(first,"skipVideoGeneration",False,"forbidden",confirm=True)
    for i,patch in enumerate([dict(maxImages=-1),dict(maxSeconds=0),dict(minSeconds=90),dict(language="zh"),dict(maxAudios=1.5)]):
        with pytest.raises(Rejected):
            wb.save_video_profile(pid,dict(template,**patch),f"invalid-{i}")


def test_expert_kickoff_pins_template_before_first_check(tmp_path):
    from test_quickstart import quick_env,IDEA
    from workbench.videoprofiles import defaults
    env,pid=quick_env(tmp_path)
    wb=env.wb
    custom=wb.save_video_profile(pid,dict(defaults()[1],id="",name="专家开工",maxSeconds=23),"create")
    selected=dict(videoChannel="fal",videoProfileId=custom["id"],skipVideoGeneration=True)
    started=wb.quick_start_prepare(pid,IDEA,"open",selections=dict(spec_overrides=selected))
    wb.save_video_profile(pid,dict(custom,maxSeconds=8),"update")
    wb._advance_continuous(started["continuousId"])
    episode=wb.episode_view(started["episodeId"])
    assert episode["kickoff"]["spec"]["videoProfile"]["maxSeconds"]==23
    assert episode["kickoff"]["spec"]["skipVideoGeneration"]


@pytest.mark.parametrize("historical",[True,False])
def test_expert_e62_windows_and_unchanged_reentry(tmp_path,historical):
    from test_continuous_wake import run_record
    from workbench.executors.fake import sections
    from workbench import timeline
    env=Env(tmp_path)
    wb=env.wb
    seconds=[[2,1,2,2,2,3],[2,2,2,3],[2,2,2,2,1,3,2],[2,2,1,1,1],[1,2,2,2],[2,2,2,3],[2,2,2,2],[2,1,1,2],[2,2,2,2]]
    segments={f"seg-{i:02d}":[s*1000 for s in values] for i,values in enumerate(seconds,1)}
    case=env.full_episode(segments=segments,through_plan=True,spec_overrides=dict(videoChannel="fal",videoProfileId="happywan",skipVideoGeneration=True))
    eid=case["eid"]
    groups=[["seg-01"],["seg-02"],["seg-03"],["seg-04","seg-05","seg-06"],["seg-07"],["seg-08"],["seg-09"]]
    if historical:
        saved_video_groups(env,eid,groups)
    else:
        groups=[list(segments)[:3], list(segments)[3:]]
        env.codex.prompt_groups=groups
    seen=[]
    def record(request):
        packet=sections(request.prompt)
        sid,=json.loads(packet["prompt_scaffold"])
        seen.append(sid)
        return directed(request,"codex")
    env.codex.script=[record]*7
    cid=run_record(env,eid,stage="prompts",phase="draft",roleProtocol=1)
    assert wb._continuous_finish_stages(cid)
    assert sorted(seen)==[g[0] for g in groups]
    decisions=[r for r in env.codex.calls if r.purpose=="prompt_grouping"]
    assert len(decisions)==int(not historical)
    if decisions:
        choices=json.loads(decisions[0].prompt.splitlines()[-1])
        assert choices["minimumGroups"]==2
        assert choices["allowedEnds"]["seg-01"]==["seg-03","seg-04"]
    view=wb.episode_view(eid)
    assert view["promptStatus"]["state"]=="已采用"
    projected=view["generationPlan"]
    fourth=projected["generationMap"]["seg-04"]
    assert [s["segment"] for s in fourth]==(groups[3] if historical else groups[1])
    windows=[w for s in fourth for w in s["shots"]]
    assert len(windows)==(13 if historical else 25) and windows[6]["shot"]=="S24"
    assert [s["duration_ms"] for s in timeline.layout(projected)["segments"]]==(
        [12000,9000,14000,23000,8000,6000,8000] if historical else [35000,45000])
    assert fourth[1]["startMs"]+2000==9000 and windows[5]["episodeStartMs"]+2000==44000
    assert timeline.layout(projected)["total_ms"]==80000
    assert len({s["id"] for s in projected["shots"]})==42
    with env.db() as db:
        basis=wb._publish_basis(db,eid)
        assert len(basis["segments"])==9
        assert basis["segments"][4]["generation"]=="seg-04"
        assert basis["segments"][4]["sourceWindow"]==fourth[1]
        assert wb._adopted_plan(db,eid)==case["plan"]
    count=len(env.codex.calls)
    assert wb._continuous_finish_stages(cid) and len(env.codex.calls)==count
    with pytest.raises(Rejected,match="09"):
        wb.episode_spec_change(eid,"videoSelection",dict(videoChannel="h3"),"late",confirm=True)


def test_capacity_preserves_original_order_boundaries_and_image_deduplication():
    segs=[dict(id=k,duration_ms=7000,strategy="flex") for k in "ABC"]
    refs={k:dict(refs=[dict(assetVersionId=x,kind="image") for x in imgs]) for k,imgs in zip("ABC",("ab","bc","de"))}
    p=dict(maxImages=3,maxSeconds=30,maxTotal=4)
    assert capacity([list("ABC")],segs,refs,p)==[["A","B"],["C"]]
    assert capacity([["A"],["B"],["C"]],segs,refs,p)==[["A"],["B"],["C"]]
    with pytest.raises(Rejected,match="A"):
        capacity([list("ABC")],segs,refs,dict(p,maxImages=0))
    for bad in ("BAC","AB","AA","ACB","ABBC"):
        with pytest.raises(Rejected):
            capacity([list(bad)],segs,refs,p)


def test_grouped_original_shot_number_and_minimum():
    from workbench.segmentintake import named_shots
    from workbench.videogroups import validate_minimum
    shots=[dict(id=f"S{18+i}",sourceSegment="seg-04" if i<5 else "seg-05") for i in range(9)]
    assert named_shots(shots,"改 seg-05 第2镜",single_segment=False)==["S24"]
    assert named_shots(shots,"改第7镜",single_segment=True)==["S24"]
    with pytest.raises(ValueError):
        named_shots(shots,"改 seg-05 第6镜",single_segment=True)
    slots=[dict(id=k,duration_ms=3000) for k in "AB"]
    validate_minimum([["A","B"]],slots,dict(minSeconds=6))
    with pytest.raises(Rejected,match="未写入"):
        validate_minimum([["A"],["B"]],slots,dict(minSeconds=6))
