"""Final layout and project-owned text, independent of the model's formatting."""
import json
from copy import deepcopy

import pytest

from helpers import Env, PUBLISH
from test_roleassembly import example
from workbench import outputtemplates as ot, roleassembly, videoprofiles
from workbench.baselineview import replace_block, source_blocks
from workbench.db import transaction
from workbench.errors import Rejected
from workbench.promptassembly import assemble
from workbench.stages import check_segment_prompt


STYLE = "Live action with natural shadows. No cartoon."
BLOCKS = {"visual_style": {"zh": "写实摄影。", "en": STYLE, "version": "v1"}}


@pytest.mark.parametrize("fmt", ["happywan", "h3"])
@pytest.mark.parametrize("grid", [False, True])
def test_shared_source_custom_output_and_frozen_legacy(fmt, grid):
    spec, reply = example("happywan" if fmt == "happywan" else "h3_official", grid)
    legacy = assemble(reply, spec)
    profile = next(p for p in videoprofiles.defaults() if p["format"] == fmt)
    edited = deepcopy(profile)
    layout = edited["outputTemplate"]
    # Explicit pre-inline fixture: a previously frozen project must still
    # render its original custom group/change fields when resumed.
    layout.pop("frame")
    layout.pop("cue")
    layout["body"] = layout["body"].replace("{{pair_rules}}", "{{pair_rules}}\n{{character_changes}}")
    layout["body"] = layout["body"].replace("{{visual_style}}\n","").replace(
        "{{story}}", "Camera direction: {{visual_style}}\n{{story}}")
    layout["identity"] = "Cast{{scope}}. {{character}}"
    layout["reference"] = "{{label}}: Source — {{description}}"
    layout["shot"] += " Hold the eyeline."
    layout["group"] = "Continuity for {{actor}}: {{states}}"
    layout["change"] = "During {{ranges}}{{source}} — {{change}}"
    custom = videoprofiles.validate(edited)
    frozen = ot.bind(spec["assembly"],custom,BLOCKS)
    local = dict(spec,assembly=frozen)
    custom["outputTemplate"]["identity"] = "Unrelated edit {{scope}} {{character}}"
    events = reply["draft"]["events"]
    for idx in (0,2):
        events[idx].setdefault("changes",[]).append(dict(role="milo",text="Wet paws."))
    entry = assemble(reply, local)
    text = entry["txt"]
    assert text.count(STYLE)==1 and "Camera direction: "+STYLE in text
    assert "Cast in shots" in text and "Unrelated edit" not in text
    assert text.count("Hold the eyeline.")==3 and text.count(": Source — ")==len(entry["refs"])
    assert "During 0–2 s, 3–5 s — Wet paws." in text and text.count("Wet paws.")==1
    assert all(text.count(p)==1 for p in roleassembly.fragments(frozen))
    assert "Continuity for " in text and "Temporary change for" not in text
    assert text.count("[Shot ")==2 and '"$10 Image 2"' in text
    assert not check_segment_prompt("s",entry,5000,"grid" if grid else "flex",["a","b","c"],windows=frozen["windows"],profile=profile)
    assert assemble(entry,local)==entry
    assert assemble(legacy,spec)==legacy and "Temporary change for" in legacy["txt"]
    assert ot.bind(spec["assembly"],{},BLOCKS)==spec["assembly"]
    reply["draft"]["summary"]=STYLE+" "+reply["draft"]["summary"]
    assert assemble(reply,local)["txt"]==text
    with pytest.raises(ValueError,match="画面风格"):
        roleassembly.check(dict(entry,txt=text.replace(STYLE,"")),entry)
    if not grid:
        changed,_=roleassembly.rebind(entry,list(reversed(deepcopy(entry["refs"]))))
        assert "Continuity for " in changed["txt"] and changed["txt"].count(STYLE)==1
        assert "from Image 1" in changed["txt"] if fmt=="happywan" else "from <Picture 1>" in changed["txt"]


@pytest.mark.parametrize("wrong", ["{{story}}","{{undefined}}","", "{{visual_style}} {{visual_style}}"])
def test_layout_validation_rejects_lost_or_unknown_parameter(wrong):
    profile=videoprofiles.defaults()[1]
    layout=profile["outputTemplate"]
    layout["body"]=layout["body"].replace("{{visual_style}}",wrong)
    with pytest.raises(Rejected,match="参数"):
        videoprofiles.validate(profile)


def test_project_style_only_matches_original_revision():
    style=dict(zh="写实摄影。",en=STYLE)
    old=json.dumps(dict(blocks=dict(visual_style=dict(zh=style["zh"])))).encode()
    assert ot.translated(old,dict(style,zh="不同版本"))==old
    data=ot.translated(old,style)
    assert source_blocks("promptStandard",data)[0]["english"]==STYLE
    revised=replace_block("promptStandard",data,"blocks.visual_style","新要求","v2","Soft light.")
    assert ot.translated(revised,style)==revised
    assert source_blocks("promptStandard",revised)[0]["english"]=="Soft light."


@pytest.mark.parametrize("fmt", ["happywan","h3"])
def test_actual_writer_and_delivery_use_kickoff_parameters(tmp_path,fmt):
    from workbench.executors.base import ExecOutcome
    from workbench.executors.fake import sections
    env=Env(tmp_path/"offline")
    wb=env.wb
    pid=wb.create_project("_template","模板测试")["projectId"]
    wb.set_publish_settings(pid,PUBLISH)
    path=tmp_path/"style.json"
    path.write_text(json.dumps(dict(blocks=BLOCKS)))
    with transaction(wb.db_path) as db:
        db.execute("UPDATE project SET production=? WHERE id=?",(json.dumps(dict(assetRoot=str(tmp_path),promptStandard=path.name)),pid))
    p=next(p for p in videoprofiles.defaults() if p["format"]==fmt)
    p["outputTemplate"]["body"]=p["outputTemplate"]["body"].replace("{{story}}","Follow the lead. {{story}}")
    saved=wb.save_video_profile(pid,dict(p,name="镜头模板",id=""),"create")
    case=env.full_episode(project_id=pid,segments={"G01":[5000]},through_plan=True,
                          spec_overrides=dict(videoProfileId=saved["id"],videoChannel="none",skipVideoGeneration=True))
    eid=case["eid"]
    path.write_text(json.dumps(dict(blocks={"visual_style":{"zh":"改动","en":"New episode only."}})))
    wb.save_video_profile(pid,dict(saved,outputTemplate=ot.default(fmt)),"later")
    sent=[]
    def answer(req):
        sent.append(req.prompt)
        packet=json.loads(sections(req.prompt)["prompt_scaffold"])["G01"]
        assert "{{visual_style}}" not in req.prompt and STYLE in req.prompt
        return ExecOutcome(True,text=json.dumps(dict(draft=dict(summary="A quiet lobby.",
            events=[dict(action="The dog waits.")],uses=["Lobby."]*len(packet["refs"]),soundscape="Room tone.",music="None"))))
    env.codex.script=[answer]
    job=wb.create_task(eid,"prompts","按段整理",prompt_images=False,executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    art=env.art(eid,"prompts")
    assert len(sent)==1 and len(art["versions"])==1
    version=art["versions"][-1]
    text=version["content"]["segments"]["G01"]["txt"]
    assert text.count(STYLE)==1 and "Follow the lead. A quiet lobby." in text
    assert "New episode only." not in text
    wb.adopt(art["id"],version["id"],None,"adopt-prompt",and_continue=True)
    env.save_adopt(eid,"publish",dict(title="First Night Shift",body="Afu takes his first night shift.",
        tags=["shiba"],suno_title="Night Shift",suno_style="lofi, quiet, 90 BPM",suno_exclude="vocals",
        cues=[dict(at="00:01.000",action="压低")]))
    did=wb.deliver(eid,"full","delivery")["deliveryId"]
    assert wb.verify_delivery(did)["ok"]
    root=wb.store.root/wb.delivery_view(did)["relpath"]
    episode=json.loads((root/"episode.json").read_bytes())
    final=(root/episode["segments"][0]["prompt"]).read_text()
    assert final.count(STYLE)==1 and "Follow the lead. A quiet lobby." in final and len(sent)==1


@pytest.mark.parametrize("fmt", ["happywan", "h3"])
@pytest.mark.parametrize("grid", [False, True])
def test_inline_changes_and_adjacent_continuity_references(fmt, grid):
    from workbench import h3rework, segmentwriting
    spec, reply = example("happywan" if fmt=="happywan" else "h3_official", grid)
    p = next(p for p in videoprofiles.defaults() if p["format"] == fmt)
    layout = p["outputTemplate"]
    assert "character_changes" not in layout["body"] and "group" not in layout
    layout.update(frame="{{label}}: Match shots {{shots}}.", cue="Match {{label}}.")
    spec["assembly"] = ot.bind(spec["assembly"],p,BLOCKS)
    guide, shape = segmentwriting._event_instructions(spec["assembly"],p)
    assert "不列角色状态表" in guide and '"changes"' not in shape
    assert "changes" not in segmentwriting._draft_repair_source({}, "changes 格式错误", spec["assembly"])[1]
    with pytest.raises(ValueError,match="action"):
        assemble(reply,spec)
    last = reply["draft"]["events"][-1]
    last.pop("changes")
    last["action"].append(" The spray darkens her coat.")
    entry = assemble(reply,spec)
    text = entry["txt"]
    assert "Identity in shots" not in text and "State of Image" not in text and "Appearance of <" not in text
    assert text.count("spray darkens")==1 and "spray darkens" in text.split("[Shot 2]")[1]
    assert text.count(STYLE)==1 and all(text.count(p)==1 for p in roleassembly.fragments(spec["assembly"]))
    assert not check_segment_prompt("s",entry,5000,"grid" if grid else "flex",["a","b","c"],windows=spec["assembly"]["windows"],profile=p)
    n = len(entry["refs"])+1
    tag = f"Image {n}" if fmt=="happywan" else f"<Picture {n}>"
    b = dict(slot=n,source="prior",note="Arrival",frameTemplate=layout["frame"],cueTemplate=layout["cue"])
    edits = h3rework.attach_frames(text,[dict(shot=1,before="The box slides.",after="The box slides left.")],[b])
    assert edits[0]["after"]=="Match "+tag+". The box slides left."
    replaced = text.replace("The box slides.",edits[0]["after"])
    result = h3rework.sync_replaced_refs(replaced,[b])
    assert result == h3rework.sync_replaced_refs(result,[b])
    assert result.splitlines()[n] == f"{tag}: Match shots 1."
    assert result.split("[Shot 2]")[1] == text.split("[Shot 2]")[1]
    assert result.count("Match shots 1.")==1
    assert "New wording" in h3rework.sync_replaced_refs(result,[dict(b,frameTemplate="{{label}}: New wording.")])
    if not grid:
        rebound,_=roleassembly.rebind(entry,list(reversed(deepcopy(entry["refs"]))))
        assert "spray darkens" in rebound["txt"] and rebound["txt"].count(STYLE)==1


@pytest.mark.parametrize("fmt", ["happywan", "h3"])
def test_appearance_feedback_names_sentences_and_recovers_old_receipt(fmt):
    from workbench.segmentwriting import _draft_repair_source
    spec, reply = example("happywan" if fmt=="happywan" else "h3_official")
    profile = next(p for p in videoprofiles.defaults() if p["format"]==fmt)
    spec["assembly"] = ot.bind(spec["assembly"],profile,BLOCKS)
    d = reply["draft"]
    d["events"][-1].pop("changes")
    d["summary"] = 'A door opens. MILO, normal house-cat size, touches the bell and LEO, normal house-cat size, changes course.'
    d["events"][0]["action"] = 'MILO reads "LEO, normal house-cat size."'
    d["events"][1]["action"] = "MILO lifts his wet face and opens his amber eyes."
    raw = json.dumps(reply)
    with pytest.raises(roleassembly.AppearanceError) as failed:
        assemble(reply,spec)
    msg = str(failed.value)
    assert "摘要" in msg and "MILO, normal house-cat size" in msg and "LEO, normal house-cat size" in msg
    assert "只用 MILO 指代" in msg and "只用 LEO 指代" in msg
    assert "第 1 镜 2–3 秒" in msg and "第 2 个窗口" in msg
    assert "opens his amber eyes." in msg and "lifts his wet face and opens his eyes." in msg
    assert "A door opens." not in msg and "MILO reads" not in msg and "第 2 镜" not in msg
    for error in (roleassembly.APPEARANCE_ERROR,msg):
        assert _draft_repair_source(raw,error,spec["assembly"],spec=spec)==(raw,msg)
    assert json.dumps(reply)==raw
    d["summary"] = "A door opens. MILO touches the bell and LEO changes course."
    d["events"][1]["action"] = "MILO lifts his wet face and opens his eyes."
    fixed = assemble(reply,spec)
    assert d["events"][0]["action"] in fixed["txt"] and d["events"][1]["action"] in fixed["txt"]


@pytest.mark.parametrize("fmt", ["happywan", "h3"])
def test_appearance_sentence_edits_only_and_no_whole_reply(fmt):
    from workbench.segmentwriting import appearance_plan
    spec, reply = example("happywan" if fmt=="happywan" else "h3_official")
    profile = next(p for p in videoprofiles.defaults() if p["format"]==fmt)
    spec["assembly"] = ot.bind(spec["assembly"],profile,BLOCKS)
    d = reply["draft"]
    d["summary"] = "A door opens. MILO and LEO are normal house-cat size. They stop."
    d["events"][0]["action"] = 'MILO reads "LEO, normal house-cat size."'
    d["events"][1]["action"] = 'The bell rings. MILO lifts his round wet face and amber eyes. He says "Yes."'
    d["events"][2] = dict(action='A lean tabby LEO holds the sign "CAFE".')
    original = deepcopy(reply)
    with pytest.raises(roleassembly.AppearanceError) as err:
        assemble(reply,spec)
    plan = appearance_plan(json.dumps(reply),str(err.value),spec,"s")
    assert len(plan.targets)==3 and "The bell rings" not in plan.prompt()
    assert "amber eyes" in plan.prompt() and "MILO reads" not in plan.prompt()
    edits=[dict(before=t["before"],after=after) for t,after in zip(plan.targets,[
        "", "MILO lifts his wet face and eyes.", 'LEO holds the sign "CAFE".'])]
    fixed=plan.apply(json.dumps(dict(edits=edits)))
    assert assemble(fixed,spec)["txt"].count(STYLE)==1
    expect=deepcopy(original)
    expect["draft"]["summary"]="A door opens.  They stop."
    expect["draft"]["events"][1]["action"]='The bell rings. MILO lifts his wet face and eyes. He says "Yes."'
    expect["draft"]["events"][2]["action"]='LEO holds the sign "CAFE".'
    assert fixed==expect and reply==original
    for bad in [reply,dict(edits=edits,summary="not allowed"),dict(edits=edits[:-1]),
                dict(edits=edits+[edits[1]]),dict(edits=edits[::-1]),dict(edits=[edits[0],edits[0],edits[2]]),
                dict(edits=[dict(edits[0],before="A door opens."),*edits[1:]]),
                dict(edits=[*edits[:2],dict(edits[2],after="The sign vanishes.")]),
                dict(edits=[*edits[:2],dict(edits[2],shot=2)]),
                dict(edits=[edits[0],dict(edits[1],after="He lifts his face. A car appears."),edits[2]])]:
        with pytest.raises(ValueError):
            plan.apply(bad)
    assert reply==original
    with pytest.raises(ValueError):
        plan.apply('{"edits":[],"edits":[]}')


@pytest.mark.parametrize("fmt", ["happywan","h3"])
def test_appearance_edits_keep_typed_role_and_other_window(fmt):
    from workbench.segmentwriting import appearance_plan
    spec,reply = example("happywan" if fmt=="happywan" else "h3_official")
    p = next(p for p in videoprofiles.defaults() if p["format"]==fmt)
    spec["assembly"]=ot.bind(spec["assembly"],p,BLOCKS)
    d=reply["draft"]
    d["events"][-1].pop("changes")
    d["events"][0]["action"]=[{"role":"milo"},", normal house-cat size, looks up."]
    plan=appearance_plan(reply,roleassembly.APPEARANCE_ERROR,spec,"s")
    before=plan.targets[0]["before"]
    after=before.replace(", normal house-cat size,","")
    fixed=plan.apply(dict(edits=[dict(before=before,after=after)]))
    assert fixed["draft"]["events"][1:]==d["events"][1:]
    assert after in assemble(fixed,spec)["txt"]
    with pytest.raises(ValueError):
        plan.apply(dict(edits=[dict(before=before,after="Someone looks up.")]))
