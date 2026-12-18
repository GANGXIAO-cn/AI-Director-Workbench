import json
from copy import deepcopy
from pathlib import Path

import pytest

from helpers import Env, PUBLISH
from workbench import generationids, imageproof, roleassembly
from workbench.db import transaction, connect
from workbench.errors import Rejected
from workbench.promptassembly import assemble
from workbench.stages import check_segment_prompt
from workbench.storage import sha256_bytes


def paired_source():
    doc = Path(__file__).resolve().parents[2] / "docs/固定角色中英文标准提示词强制引用与免审修改方案_20261217.md"
    phrases = [line[2:] for line in doc.read_text().splitlines() if line.startswith("> ")]
    assert len(phrases) == 8 and "短袖" in phrases[0] and "short-sleeved" in phrases[1]
    def row(i):
        return dict(video_zh=phrases[2*i], video_en=phrases[2*i+1], video_zh_version="v2", video_en_version="v2", sha256=str(i))
    return dict(appearanceSchema=2, roles={k: row(i) for i,k in enumerate(("milo","leo","woman"))},
                pair_rules={"milo+leo":row(3)})


def test_paired_revision_freezes_new_kickoffs_without_changing_existing(tmp_path):
    env = Env(tmp_path / "service")
    wb = env.wb
    pid = wb.create_project("_template","试制")["projectId"]
    wb.set_publish_settings(pid,PUBLISH)
    latest = paired_source()
    path = tmp_path / "roles.json"
    old = {k:{name:dict(video_zh="旧稿",video_zh_version="v1",sha256=r["sha256"]) for name,r in latest[k].items()}
           for k in ("roles","pair_rules")}
    path.write_text(json.dumps(old))
    with transaction(wb.db_path) as db:
        db.execute("UPDATE project SET production=? WHERE id=?", (json.dumps(dict(assetRoot=str(tmp_path),characterStandard=path.name)),pid))
    _, e69 = env.new_episode(project_id=pid,code="E69")
    _, e70 = env.new_episode(project_id=pid,code="E70")
    digest, rev = sha256_bytes(path.read_bytes()), 0
    edits = []
    for section in ("roles","pair_rules"):
        for name, values in latest[section].items():
            opts = dict(project_id=pid,kind="characterStandard",block_key=section+"."+name,
                        text=values["video_zh"],english=values["video_en"],expected_sha=digest,expected_revision=rev)
            preview = wb.revise_baseline(**opts)
            result = wb.revise_baseline(**opts,preview_hash=preview["previewHash"])
            digest,rev = result["sha256"],result["revision"]
            edits.append(result["revisionId"])
    _, e71 = env.new_episode(project_id=pid,code="E71")
    def read(eid):
        with connect(wb.db_path) as db:
            return json.loads(next(e["text"] for e in wb._source_entries(db,eid,"prompts") if e["role"]=="characterStandard"))
    assert read(e69)==read(e70)==old
    for edit in edits:
        p = wb.follow_baseline(pid,e70,edit)
        wb.follow_baseline(pid,e70,edit,p["previewHash"])
    assert read(e69)==old and read(e70)==read(e71)
    for section in ("roles","pair_rules"):
        for name, values in latest[section].items():
            assert read(e71)[section][name]==dict(values,zh=values["video_zh"],en=values["video_en"])


def example(fmt, grid=False):
    windows = [dict(id="a",duration_ms=2000),dict(id="b",duration_ms=1000,continuation="same"),
               dict(id="c",duration_ms=2000)]
    if grid:
        for i,w in enumerate(windows,1):
            w["gridCell"]=i
    refs = [dict(assetVersionId=k,kind="image",label=f"图片{i+1}",sha256=str(i),grid=grid)
            for i,k in enumerate(["panel"] if grid else ["milo","leo","woman","dress"])]
    labels={r:"图片1" if grid else f"图片{i+1}" for i,r in enumerate(["milo","leo","woman"])}
    roles = roleassembly.standards_for(paired_source(),labels,dict(milo=["a","b","c"],leo=["a"],woman=["c"]),grid)
    spec = dict(prompt_format=fmt,refs=refs,assembly=roleassembly.scaffold(roles,refs,windows))
    draft = dict(summary="They race to the lobby.",uses=[""] if grid else ["","","","Travel outfit."],
                 events=[dict(action=[{"role":"milo"},' hands the sign "$10 Image 2" to ',{"role":"leo"},"."]),
                         dict(action="The box slides."),
                         dict(action=[{"role":"woman"}," stops it. Her coat hem sways."],
                              changes=[dict(role="woman",text="A tan coat.",**({} if grid else {"asset":"dress"}))])],
                 soundscape="A thud.")
    return spec,dict(draft=draft)


def test_draft_string_cannot_be_treated_as_event_objects():
    from workbench import segmentwriting as sw
    spec, reply = example("happywan")
    prose = "A complete shot sequence.\\n0–2s The camera pans."
    with pytest.raises(ValueError, match="draft.*对象"):
        assemble({"draft":prose},spec)
    assert assemble({"draft":json.dumps(reply["draft"])},spec) == assemble(reply,spec)
    guide = sw._draft_structure(spec["assembly"])
    assert '{"draft":{"summary":' in guide and "3 events" in guide and "4 uses" in guide
    assert sw._draft_repair_source(json.dumps({"draft":prose}), "old error") == (prose, roleassembly.DRAFT_TYPE_ERROR)
    assert sw._draft_repair_source(reply, "wrong use") == (reply, "wrong use")


def test_change_prose_gets_a_scoped_correction_without_guessing_the_role():
    from workbench import segmentwriting as sw
    spec, reply = example("happywan")
    reply["draft"]["events"][2]["changes"] = ["The hat blows off."]
    with pytest.raises(ValueError, match="窗口 3.*role.*text"):
        assemble(reply, spec)
    prior, issue = sw._draft_repair_source(json.dumps(reply), "string indices must be integers, not 'str'")
    assert prior == reply
    assert "窗口 3" in issue and "role" in issue and "text" in issue
    assert '"changes":[{"role":' in sw._draft_structure(spec["assembly"])


@pytest.mark.parametrize("fmt",["h3_official","happywan"])
@pytest.mark.parametrize("grid",[False, True])
def test_writer_needs_no_ids_render_lock_and_real_media(fmt,grid):
    spec,reply = example(fmt,grid)
    entry=assemble(reply,spec)
    assert not check_segment_prompt("s",entry,5000,"grid" if grid else "flex",["a","b","c"],windows=spec["assembly"]["windows"])
    assert all(entry["txt"].count(p)==1 for p in roleassembly.fragments(entry["assembly"]))
    assert entry==assemble(entry,spec)
    assert entry["txt"].index("A tan coat.") < entry["txt"].index("[Shot 1]")
    assert "3–5 s" in entry["txt"] and "[Shot 3]" not in entry["txt"]
    assert len(entry["refs"])==(1 if grid else 4)
    edited=dict(entry,txt=entry["txt"].replace("MILO","wrong"))
    with pytest.raises(ValueError):
        assemble(edited,spec,previous=entry)
    with pytest.raises(ValueError):
        roleassembly.check(dict(entry,refs=entry["refs"][1:]),entry)
    if grid:
        assert "Panel 3" in entry["txt"] and "<Picture 2>" not in entry["txt"]
    else:
        with pytest.raises(Rejected):
            roleassembly.rebind(entry,deepcopy(entry["refs"][1:]))
        rebound,_ = roleassembly.rebind(entry,deepcopy(entry["refs"][::-1]))
        assert '"$10 Image 2"' in rebound["txt"] and 'Her coat hem sways.' in rebound["txt"]
        assert ("from Image 1" if fmt=="happywan" else "from <Picture 1>") in rebound["txt"]


@pytest.mark.parametrize("fmt", ["h3_official", "happywan"])
@pytest.mark.parametrize("grid", [False, True])
def test_supporting_cast_is_scoped_separately_from_fixed_appearance(fmt, grid):
    spec, reply = example(fmt, grid)
    windows = deepcopy(spec["assembly"]["windows"])
    windows[0]["visibleRoles"] = ["milo", "leo", "porter", "hotel_guest"]
    windows[1]["visibleRoles"] = ["milo", "porter"]
    windows[2]["visibleRoles"] = ["milo", "woman"]
    if not grid:
        spec["refs"].append(dict(assetVersionId="uniform", label="图片5", kind="image", grid=False,
                                 usage=["identity"], subjectIds=["porter"], shots=["a","b"]))
        reply["draft"]["uses"].append("Hotel porter identity.")
    spec["assembly"] = roleassembly.scaffold(spec["assembly"]["roles"], spec["refs"], windows)
    first, second, last = reply["draft"]["events"]
    first["action"] = [dict(role="porter"), " waves to the ", dict(role="hotel_guest"), "."]
    second["action"] = [dict(role="porter"), " steps aside."]
    for event in (first, second):
        event["changes"] = [dict(role="porter", text="A wet cap.")]
    entry = assemble(reply, spec)
    actor = "porter" if grid else "Image 5" if fmt == "happywan" else "<Subject 5>"
    assert actor+" waves to the hotel guest." in entry["txt"]
    assert actor+" steps aside." in entry["txt"]
    assert entry["txt"].count("A wet cap.") == 1
    assert "Temporary change for "+actor+" (0–3 s): A wet cap." in entry["txt"]
    assert len(entry["refs"]) == (1 if grid else 5)
    assert all(entry["txt"].count(p)==1 for p in roleassembly.fragments(entry["assembly"]))
    assert assemble(entry, spec) == entry
    repeated = dict(entry, txt=entry["txt"].replace(actor+" steps aside.", actor+" wears a red cap."))
    with pytest.raises(ValueError, match="外观和服装"):
        roleassembly.check(repeated, entry)
    for part in [dict(role="porter"), dict(role="hotel_guest"), dict(role="offscreen"),
                 dict(asset="uniform"), dict(role="leo")]:
        last["action"] = [part, " walks away."]
        with pytest.raises(ValueError, match="第 2 镜"):
            assemble(reply, spec)


def test_replay_compares_actual_shots_and_images_without_rewriting_frozen_inputs():
    from workbench.segmentwriting import replay_keys
    spec, _ = example("h3_official")
    spec["restoredDigest"] = "sealed"
    shots = [dict(w,segment="s",visibleRoles=["milo","porter"]) for w in spec["assembly"]["windows"]]
    plan = dict(shots=shots, layout=dict(segments=[dict(id="s")]))
    old = dict(prompt_scaffold={"s":spec}, plan_layout=plan,
               material_use_conclusions={"s":[dict(reference=dict(assetVersionId="milo"))]})
    def keys(data):
        return replay_keys([dict(role=k,name=k,text=json.dumps(v)) for k,v in data.items()], None)
    current = deepcopy(old)
    new = current["prompt_scaffold"]["s"]
    new.pop("restoredDigest")
    new["assembly"]["windows"] = [dict(w,visibleRoles=shots[i]["visibleRoles"])
                                  for i,w in enumerate(new["assembly"]["windows"])]
    current["material_use_conclusions"]["s"][0]["reference"]["sha256"] = "0"
    assert keys(old) == keys(current)
    assert "visibleRoles" not in spec["assembly"]["windows"][0] and spec["restoredDigest"] == "sealed"
    changed = deepcopy(current)
    changed["plan_layout"]["shots"][0]["visibleRoles"].remove("porter")
    assert keys(old) != keys(changed)
    changed = deepcopy(current)
    changed["prompt_scaffold"]["s"]["refs"][0]["sha256"] = "replacement"
    assert keys(old) != keys(changed)
    current["material_use_conclusions"]["s"][0]["reference"]["sha256"] = "different"
    assert keys(old) != keys(current)


def test_separate_shots_review_and_photo():
    s = paired_source()
    roles = roleassembly.standards_for(s,dict(milo="图片1",leo="图片2"),dict(milo=["a"],leo=["b"]),False)
    assert not any(r.get("pairs") for r in roles)
    spec,_=example("h3_official")
    spec["refs"][0]["sha256"]="outfit"
    with pytest.raises(ValueError,match="身份原图"):
        roleassembly.scaffold(roles,spec["refs"],[])
    fixed = dict(target="fixed",id="A",reason="Rewrite identity")
    valid = dict(target="event",id="B",reason="Reverse gaze")
    ruling = dict(action="revise",editableApproved=True,findings=[fixed],assetIds=["A","B"],localEdit=[fixed,valid])
    assert imageproof.editable_ruling(ruling)["action"]=="approve"
    mixed=imageproof.editable_ruling(dict(ruling,findings=[fixed,valid]))
    assert mixed["assetIds"]==["B"] and mixed["localEdit"]==[valid] and mixed["reason"]==valid["reason"]


def test_merged_episode_original_scope_and_selected_exports():
    rows=[]
    for i,(first,lengths) in enumerate([(1,[7,8,7,7]),(5,[10,10,9]),(8,[12]),(9,[12])]):
        parts=[]
        clock=0
        for j,secs in enumerate(lengths):
            parts.append(dict(segment=f"seg-{first+j:02d}",startMs=clock,endMs=clock+secs*1000))
            clock+=secs*1000
        rows.append(dict(id=f"seg-{first:02d}",sources=parts,order=i,duration_ms=clock))
    labels=generationids.index(dict(segments=rows[::-1],generationMap={r["id"]:r["sources"] for r in rows}))
    shown=[dict(r,displayId=labels[r["id"]]) for r in rows]
    assert [r["duration_ms"] for r in shown]==[29000,29000,12000,12000]
    assert [r["displayId"] for r in shown[1::2]]==["seg-02","seg-04"]
    assert generationids.locate("修改 seg-02",shown)==[dict(segment="seg-05")]
    assert generationids.locate("原拍摄段 seg-02",shown)==[dict(segment="seg-01",source="seg-02",startMs=7000,endMs=15000)]
    with pytest.raises(ValueError):
        generationids.locate("修改 seg-05",shown)


def test_manual_action_cannot_redefine_costume_or_lose_quoted_words():
    spec,reply=example("h3_official")
    entry=assemble(reply,spec)
    for bad in ("MILO wears a red shirt.","<Subject 1>, wearing a red shirt, stops."):
        with pytest.raises(ValueError,match="服装"):
            assemble(dict(entry,txt=entry["txt"].replace("The box slides.",bad)),spec,previous=entry)
    revised=dict(entry,txt=entry["txt"].replace("The box slides.",'The box reads "MILO wears yellow".'))
    assert assemble(revised,spec,previous=entry)==revised
    assert assemble(revised,spec,previous=revised)==revised


def test_custom_profile_keeps_creative_rules_but_discards_layout_example():
    from workbench.videoprofiles import defaults
    from workbench.videoformats import event_contract
    profile=defaults()[0]
    profile.update(supplement="Use a slow dolly.",h3Example="Example to discard")
    profile["sections"]["scene"]="Use cool shadows."
    text=event_contract(profile)
    assert "Use a slow dolly." in text and "Use cool shadows." in text
    assert "Example to discard" not in text and "<Picture 1>" not in text


def test_real_order_keeps_approved_bilingual_role_and_no_fixed_only_rewrite(tmp_path,monkeypatch):
    from test_fixedimage import checks, setup_role
    env,wb,cid,eid,portrait,_=setup_role(tmp_path,monkeypatch)
    rec=paired_source()["roles"]["milo"]
    role=dict(id="milo",text=rec["video_zh"],en=rec["video_en"],detail=rec["video_zh"],
              paired=True,imageSha=wb.asset_version(portrait)["sha256"],pairs={})
    monkeypatch.setattr(wb,"_fixed_standards",lambda *a,**kw:{"milo":role,"lead":role})
    need=wb._need(eid,"bell")
    raw="本图临时变化，双爪戴蓝手套。MILO 拿起铃铛。"
    wb.set_asset_need(eid,"bell",need["revision"],"edit_prompt","fresh",prompt=raw)
    env.codex.image_prompt_script=[lambda req:dict(action="revise",reason="改固定原文",editableApproved=True,
                                                  findings=[dict(target="fixed",reason="改固定原文")])]
    sent=[]
    submit=env.images.submit
    monkeypatch.setattr(env.images,"submit",lambda req:(sent.append(req),submit(req))[1])
    wb._image_generate(cid,wb._need(eid,"bell"))
    assert len(checks(env))==len(sent)==1
    full=checks(env)[0]["full"]
    assert full==sent[0]["prompt"] and full.startswith(role["text"]+"\n"+raw)
    assert full.count(role["text"])==1 and "全图无字" not in full and len(sent[0]["inputs"])==1
    with env.db() as db:
        pid=db.execute("select project_id from episode where id=?",(eid,)).fetchone()[0]
    base=env.image(pid,eid,"另一个底图","state",rgb=(100,20,40))["versionId"]
    target=dict(name="另一个底图",category="state",assetId=wb.asset_version(base)["asset_id"],roles=["milo"])
    proof=imageproof.ensure(wb,cid,wb._need(eid,"bell"),"以第一张为底图。"+raw,repair=True)
    result=wb.create_batch(eid,"fake-image","edit",[dict(prompt=proof["raw"],inputs=[base],target=target)],
                           "64x64",command_id="repair",prompt_proofs={"bell":proof})
    item=wb.batch_view(result["batchId"])["spec"]["items"][0]
    assert item["inputs"]==[base,portrait] and item["prompt"]==proof["full"]
    assert item["prompt"].count(role["text"])==1


def test_grid_uses_only_roles_present_and_keeps_chest_letters():
    from workbench import fixedimage
    s=paired_source()
    records={k:dict(id=k,paired=True,text=r["video_zh"],en=r["video_en"],pairs=s["pair_rules"])
             for k,r in s["roles"].items()}
    class Grid:
        def _fixed_standards(self,*args):
            return records
        def _adopted_content(self,*args):
            return dict(shots=[dict(segment="s",visibleRoles=["leo","milo"])])
    item=dict(target=dict(roles=["milo","leo"],grid=True),prompt="三行三列，无文字。第七格猫举起铃铛。",segments=["s"],inputs=["board"])
    output=fixedimage.bind(Grid(),None,"e",item,None)
    assert output["inputs"]==["board"]
    assert output["prompt"].startswith(records["milo"]["text"]+"\n"+records["leo"]["text"]+"\n"+s["pair_rules"]["milo+leo"]["video_zh"])
    assert "，无文字" not in output["prompt"] and "第七格猫举起铃铛。" in output["prompt"]


def test_bound_frame_inserts_slot_without_extra_writer_round(tmp_path, monkeypatch):
    from test_h3rework import ORIGINAL, OLD, NEW
    from workbench import h3rework,videosegment
    from workbench.executors.base import ExecOutcome
    calls=[]
    class Writer:
        reads_images=False
        def start(self,req):
            calls.append(req)
            assert "shot" not in req.schema["properties"]["edits"]["items"]["required"]
            assert "逐字写出这些图号" not in req.prompt
            return ExecOutcome(True,structured=dict(edits=[dict(before=OLD,after=NEW)]))
    monkeypatch.setattr(videosegment,"episode_expert",lambda *_:(Writer(),{}, {},None))
    binding=dict(slot=3,imageHash="fixture",source="seg-01",note="保持车轮方向")
    for _ in range(2):
        result=h3rework.compile_revision(tmp_path,"d",ORIGINAL,[],[binding],tmp_path)
        assert "Continue from <Picture 3>. "+NEW in result
        assert result.split("[Shot 2]")[0]==ORIGINAL.split("[Shot 2]")[0]
    assert len(calls)==1


def test_remake_binds_project_snapshot_and_rejects_changed_identity(tmp_path,monkeypatch):
    from workbench.remake import RemakeStore
    from workbench.storage import canonical
    env=Env(tmp_path/"fixture")
    wb=env.wb
    rm=RemakeStore(tmp_path,wb)
    standard=paired_source()
    state=dict(id="rm",roleSnapshot=wb.store.put_blob(canonical(standard)),backgroundDescriptions={"s":dict(source="all-frames")},
               assets=[dict(id=k,category="character",title=k,actionMode="replace",boundImageUrl="/api/blob/"+str(i),segments=["s"])
                       for i,k in enumerate(("milo","leo"))])
    seg=dict(id="s",duration=4)
    calls=[]
    def write(*args):
        calls.append(1)
        return dict(draft=dict(summary="A race.",uses=["",""],soundscape="Running.",
                    events=[dict(visible=["milo"],action=[dict(role="milo")," turns."]),
                            dict(visible=["leo"],action=[dict(role="leo")," runs."])]))
    monkeypatch.setattr(rm,"_write_segment_prompt_with_model",write)
    result=rm._build_single_segment_prompt(state,seg)
    assert result["validation"]["ok"]
    assert standard["roles"]["milo"]["video_en"] in result["promptText"]
    assert standard["pair_rules"]["milo+leo"]["video_en"] not in result["promptText"]
    with pytest.raises(Rejected):
        rm._bind_prompt(state,result,result["promptText"].replace("MILO","LEO"))
    state["assets"][0]["boundImageUrl"]="/api/blob/outfit"
    with pytest.raises(Rejected):
        rm._build_single_segment_prompt(state,seg)
    assert len(calls)==1


def test_recovered_reply_has_independent_subjects_and_is_idempotent():
    from workbench.storage import canonical
    standard=paired_source()
    refs=[dict(assetVersionId="cat",kind="image",label="图片1",sha256="0",grid=False),
          dict(assetVersionId="outfit",kind="image",label="图片2",sha256="4",grid=False),
          dict(assetVersionId="cart",kind="image",label="图片3",sha256="5",grid=False)]
    roles=roleassembly.standards_for(standard,dict(milo="图片1"),dict(milo=["a"]),False)
    spec=dict(prompt_format="h3_official",refs=refs,assembly=roleassembly.scaffold(roles,refs,[dict(id="a",duration_ms=3000)]))
    original=dict(txt="subject_definitions:\n<Subject 1> is MILO from <Picture 1>.\n<Subject 2> is the cart from <Picture 3>.\n"
                      "summary:\nA race.\nretention_analysis:\nThe cart is red.\ndetailed_description:\n"
                      '[Shot 1] <Subject 1>, wearing a cap, grabs <Subject 2>. The cap flutters. The price reads "$2".\n'
                      "overall_soundscape:\nWheels.\nnon_diegetic_music:\nN/A",sound=dict(bgm=False))
    selected=dict(subjects={"milo":"<Subject 1>"},changes=["<Subject 1> wears a cap from <Picture 2> in shot 1."],
                  edits=[(", wearing a cap,","",1)])
    result=roleassembly.restore(original,spec,selected)
    spec["restoredDigest"]=sha256_bytes(canonical(result))
    assert assemble(result,spec)==result and "wearing a cap" in original["txt"]
    with pytest.raises(ValueError):
        assemble(dict(result,txt=result["txt"].replace("grabs","loses")),spec)
    rebound,_=roleassembly.rebind(result,deepcopy(refs[::-1]))
    assert '<Subject 2> is the cart from <Picture 1>' in rebound["txt"]
    assert '<Subject 1> from <Picture 3>' in rebound["txt"]
    assert 'grabs <Subject 2>. The cap flutters. The price reads "$2".' in rebound["txt"]
    assert rebound["sound"]==original["sound"]


def test_version_freezes_disambiguation_after_split(tmp_path):
    from types import SimpleNamespace
    import sqlite3
    from workbench.storage import Store
    wb=SimpleNamespace(store=Store(tmp_path))
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE app_setting(key,value)")
        db.execute("CREATE TABLE version(id,source_run_id,base_id)")
        for name,ids in (("old",["seg-01","seg-03","seg-05"]),("new",["seg-01","seg-02","seg-03","seg-05"])):
            plan=dict(segments=[dict(id=k) for k in ids],generationMap={k:[0,1] if k=="seg-03" else [0] for k in ids})
            db.execute("INSERT INTO app_setting VALUES(?,?)",("generation-order:"+name,json.dumps(plan)))
        db.execute("INSERT INTO version VALUES('edit','run','old')")
        for name,expected in (("new","seg-03"),("old","seg-05"),("edit","seg-05")):
            labels=generationids.index(generationids.for_version(wb,db,name))
            rows=[dict(id=k,displayId=v) for k,v in labels.items()]
            assert generationids.locate("修改 seg-03",rows)==[dict(segment=expected)]
        assert db.total_changes==3


def manually_ordered_case(tmp_path,monkeypatch):
    from test_video_groups import grouped_prompt_case
    c=grouped_prompt_case(tmp_path,monkeypatch)
    vid=c.base
    extra=[]
    for i,purpose in enumerate(("A blue cup handle.","The library layout.")):
        aid=c.env.image(c.case["pid"],c.eid,"道具"+str(i),"prop",rgb=(70,90+i,100))["versionId"]
        extra.append(aid)
        vid=c.wb.edit_prompt_reference(vid,c.sid,"add","add-"+str(i),asset_id=aid,purpose=purpose)["versionId"]
    before=c.wb._continuous_version(vid)["segments"][c.sid]
    order=[r["assetVersionId"] for r in before["refs"]]
    order[-2:]=extra[::-1]
    preview=c.wb.reorder_refs(vid,c.sid,order,"preview")
    assert "preview" in preview and "versionId" not in preview
    assert c.wb._continuous_version(vid)["segments"][c.sid]==before
    c.original_order=vid
    c.ordered=c.wb.reorder_refs(vid,c.sid,order,"confirm",confirm=True)["versionId"]
    c.order=order
    return c


def test_confirmed_reorder_preserves_asset_use(tmp_path,monkeypatch):
    from workbench.executors.fake import sections
    from workbench.executors.base import ExecOutcome
    c=manually_ordered_case(tmp_path,monkeypatch)
    old = c.wb._continuous_version(c.ordered)
    entry=old["segments"][c.sid]
    assert [r["assetVersionId"] for r in entry["refs"]]==c.order
    received=[]
    def reordered(req):
        packet=sections(req.prompt)
        refs=json.loads(packet["prompt_scaffold"])[c.sid]["refs"]
        received.append(([r["assetVersionId"] for r in refs],req.images))
        draft=deepcopy(entry["draft"])
        draft["uses"][-2:]=["The library layout.","A blue cup handle."]
        draft["events"][1]["action"]="He raises his hat."
        return ExecOutcome(True,text=json.dumps(dict(draft=draft)))
    result=c.submit("修改第二段的画面",base=c.ordered,responses=[reordered]*2,images=True)
    assert len(received)==1 and received[0][0]==c.order
    assert [sha256_bytes(path.read_bytes()) for path in received[0][1]]==[c.wb.asset_version(vid)["sha256"] for vid in c.order]
    revised=result["content"]["segments"][c.sid]
    assert revised["refs"]==entry["refs"]
    assert revised["txt"]==entry["txt"].replace("He yanks the hat.","He raises his hat.")
    assert revised["draft"]["uses"]==entry["draft"]["uses"]
    assert old["segments"][c.ids[0]]==result["content"]["segments"][c.ids[0]]


def test_manual_reference_change_survives_revision(tmp_path,monkeypatch):
    from test_video_groups import edit_response
    c=manually_ordered_case(tmp_path,monkeypatch)
    aid=c.env.image(c.case["pid"],c.eid,"新杯子","prop",rgb=(110,70,55))["versionId"]
    vid=c.wb.edit_prompt_reference(c.ordered,c.sid,"replace","replace",asset_id=aid,
                                  previous_id=c.order[-1])["versionId"]
    base=c.wb._continuous_version(vid)["segments"][c.sid]
    calls=[]
    edited=c.submit("只改第二段第2镜",base=vid,images=True,
        responses=[edit_response(calls,"He yanks the hat.","He lifts the hat.")]*2)
    assert len(calls)==1 and c.order[-1] not in calls[0].prompt
    assert [sha256_bytes(path.read_bytes()) for path in calls[0].images]==[c.wb.asset_version(r["assetVersionId"])["sha256"] for r in base["refs"]]
    after=edited["content"]["segments"][c.sid]
    assert after["refs"]==base["refs"] and after["txt"]==base["txt"].replace("He yanks the hat.","He lifts the hat.")


@pytest.mark.parametrize("fmt",["h3_official","happywan"])
def test_identity_purpose_slots_follow_uploaded_order(fmt):
    from workbench import segmentwriting as sw
    spec, raw = example(fmt)
    spec["refs"].append(dict(assetVersionId="room",kind="image",label="图片5",sha256="55"))
    spec["assembly"]["subjects"].append("room")
    raw["draft"]["uses"].append("Study layout.")
    old=assemble(raw,spec)
    moved=deepcopy(old["refs"])
    moved[0],moved[4]=moved[4],moved[0]
    saved,_=roleassembly.rebind(old,moved)
    spec=dict(spec,refs=saved["refs"],assembly=saved["assembly"])
    _,shape=sw._event_instructions(spec["assembly"],dict(),spec["refs"])
    uses=json.loads(next(line for line in shape.splitlines() if line.startswith("{")))["draft"]["uses"]
    assert [i for i,p in enumerate(uses,1) if not p]==[2,3,5]
    adjusted=deepcopy(raw)
    adjusted["draft"]["uses"]=["Study layout.","","","Travel outfit.",""]
    normalized=sw.ordered_reply(adjusted,spec)
    assert normalized["draft"]["uses"]==raw["draft"]["uses"]
    assert assemble(normalized,spec)["txt"]==saved["txt"]
    assert sw.ordered_reply(saved,spec)==saved and adjusted["draft"]["uses"][0]=="Study layout."


@pytest.mark.parametrize("fmt",["happywan","h3"])
def test_identity_upload_order_through_correction_and_delivery(tmp_path,monkeypatch,fmt):
    """Use six distinct PNGs and the real preview, reorder, intake and delivery paths."""
    from workbench import promptdraft
    from workbench.executors.fake import sections
    from workbench.executors.base import ExecOutcome
    from workbench.materialcontext import binding_context
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={"G01":[4000,5000]},through_plan=True,
        spec_overrides=dict(videoProfileId=fmt,videoChannel="none",skipVideoGeneration=True))
    eid=case["eid"]
    shots=case["plan"]["shots"]
    keys=[s["id"] for s in shots]
    ids=[case["img"]["versionId"]]+[env.image(case["pid"],eid,"图"+str(i),
            "identity" if i<=3 else "prop",rgb=(20*i,90,15))["versionId"] for i in range(2,7)]
    refs=[dict(assetVersionId=aid,kind="image",label=f"图片{i}",grid=False,role="固定角色" if i<=3 else "物品布置",
               sha256=wb.asset_version(aid)["sha256"],shots=keys) for i,aid in enumerate(ids,1)]
    source=paired_source()
    names=["milo","leo","woman"]
    for name,ref in zip(names,refs):
        source["roles"][name]["sha256"]=ref["sha256"]
    roles=roleassembly.standards_for(source,dict(zip(names,[r["label"] for r in refs])),
                                     {name:keys for name in names},False)
    frozen=dict(refs=refs,assembly=roleassembly.scaffold(roles,refs,shots),
                materialUses=[binding_context(r) for r in refs])
    # This is the original, stable 08 assignment, before either manual reorder.
    monkeypatch.setattr(promptdraft,"draft",lambda *a,**k:dict(segments={"G01":deepcopy(frozen)}))
    purposes=dict(zip(ids,["","","","A blue scarf.","Study layout.","A silver bell."]))
    order=list(ids)
    calls=[]
    def writer(req):
        spec=json.loads(sections(req.prompt)["prompt_scaffold"])["G01"]
        actual=[r["assetVersionId"] for r in spec["refs"]]
        hashes=[sha256_bytes(p.read_bytes()) for p in req.images]
        assert actual==order and hashes==[wb.asset_version(aid)["sha256"] for aid in order]
        calls.append(req)
        if len(calls)==4:
            return ExecOutcome(True,text=json.dumps(dict(edits=[dict(before="He waits.",after="He sits.")])))
        shape=json.loads(next(line for line in req.prompt.splitlines() if line.startswith('{"draft":{"summary":"Story and camera')))
        slots=[i for i,p in enumerate(shape["draft"]["uses"],1) if not p]
        assert slots==([1,2,3] if len(calls)==1 else [2,3,5])
        if len(calls)==2:
            return ExecOutcome(True,text="{}")
        return ExecOutcome(True,text=json.dumps(dict(draft=dict(summary="A meeting.",
            uses=[purposes[aid] for aid in order],events=[dict(action="He waits."),dict(action="He looks up.")],
            soundscape="A floorboard creaks.",music="None"))))
    def write(goal,base=None):
        env.codex.script=[writer]*2
        job=wb.create_task(eid,"prompts",goal,prompt_images=True,base_version_id=base,
            prompt_segments=["G01"] if base else None,executor={"create":{"provider":"codex"}})
        env.drain(job["runId"])
        with env.db() as db:
            status,problem=db.execute("SELECT status,diagnostic FROM run WHERE id=?",(job["runId"],)).fetchone()
            assert status=="succeeded",problem
        return env.art(eid,"prompts")["versions"][-1]
    initial=write("初稿")
    order[0],order[4]=order[4],order[0]
    preview=wb.reorder_refs(initial["id"],"G01",order,"preview")
    assert "versionId" not in preview and [r["assetVersionId"] for r in initial["content"]["segments"]["G01"]["refs"]]==ids
    ordered=wb.reorder_refs(initial["id"],"G01",order,"reorder",confirm=True)["versionId"]
    confirmed=wb._continuous_version(ordered)["segments"]["G01"]
    full=write("改本段动作",ordered)
    local=write("只改第1镜",full["id"])
    assert len(calls)==4
    for version in (full,local):
        saved=version["content"]["segments"]["G01"]
        assert saved["assembly"]==confirmed["assembly"] and saved["draft"]["uses"]==[purposes[a] for a in ids]
        assert saved["refs"]==confirmed["refs"]
        assert saved["txt"]==confirmed["txt"].replace("He waits.","He sits." if version is local else "He waits.")
        roleassembly.check(saved,confirmed)
    art=env.art(eid,"prompts")
    wb.adopt(art["id"],local["id"],None,"chosen",and_continue=True)
    did=wb.deliver(eid,"trial","isolated-trial",segments=["G01"])["deliveryId"]
    root=wb.store.root/wb.delivery_view(did)["relpath"]
    delivered=json.loads((root/"episode.json").read_bytes())["segments"][0]
    assert [r["asset_id"] for r in delivered["references"]]==order
    assert [r["shots"] for r in delivered["references"]]==[keys]*6
    assert (root/delivered["prompt"]).read_text()==saved["txt"] and wb.verify_delivery(did)["ok"]


def test_named_edit_stops_before_any_writer_when_required_image_changed(tmp_path,monkeypatch):
    from test_video_groups import grouped_prompt_case,edit_response
    from helpers import saved_video_groups
    c=grouped_prompt_case(tmp_path,monkeypatch)
    aid=c.env.image(c.case["pid"],c.eid,"新桌子","prop",rgb=(33,48,61))["versionId"]
    plan=c.case["plan"]
    plan["shots"][9]["startAssetId"]=aid
    c.env.save_adopt(c.eid,"plan",plan,"changed-binding")
    saved_video_groups(c.env,c.eid,[c.ids[:4],c.ids[4:]])
    count=len(c.env.codex.calls)
    calls=[]
    c.env.codex.script=[edit_response(calls,"The dog taps key 1.","He pauses."),
                        edit_response(calls,"He yanks the hat.","He tips his hat.")]
    job=c.wb.create_task(c.eid,"prompts","只改第一段第1镜，第二段第2镜",base_version_id=c.base,
                         prompt_images=True,executor={"create":{"provider":"codex"}})
    c.env.drain(job["runId"])
    assert not calls and len(c.env.codex.calls)==count
    assert [v["id"] for v in c.env.art(c.eid,"prompts")["versions"]]==[c.base]
    with c.env.db() as db:
        r=db.execute("SELECT status,diagnostic FROM run WHERE id=?",(job["runId"],)).fetchone()
    assert r["status"]=="failed" and "参考图已改变" in r["diagnostic"]
