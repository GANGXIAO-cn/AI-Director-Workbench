import json
import pytest
from helpers import Env, saved_video_groups
from workbench.videogroups import capacity, project
from workbench.specs import creative_spec
from workbench.errors import Rejected
from workbench.executors.fake import directed


@pytest.mark.parametrize("fmt,details", [
    ("happywan", ("dialogue priority", "spatial relationships", "camera movement", "sound cues",
                  "alternate states", "approved transitions", "prior shot’s ending state")),
    ("h3", ("first or last frame", "visible goal", "camera movement", "action-synced effects",
            "which views", "instrument", "without inventing cuts")),
])
def test_event_writer_preserves_direction_in_edited_and_saved_templates(fmt, details):
    from copy import deepcopy
    from workbench import videoprofiles, videoformats as vf
    profile = next(p for p in videoprofiles.defaults() if p["format"] == fmt)
    original = vf.writing_contract(profile)
    for key in ("instructions", "scene", "shots", "sound", "references", "supplement"):
        target = profile if key in ("instructions", "supplement") else profile["sections"]
        target[key] = target.get(key, "") + "\nDirector's " + key + " cue."
    saved = deepcopy(profile)
    for p in (profile, dict(format=fmt, instructions=getattr(vf, fmt.upper()+"_INSTRUCTIONS"))):
        text = vf.event_contract(p)
        assert all(s in text for s in details), text
        for layout in ("Use these headings", "use six sections", "subject_definitions:", "Story and camera:",
                       "[Shot 1]", "Start each shot on a new line", "Music: None", "Example of structure",
                       "Number each kind", "Number each media", "只交变化和镜头事件"):
            assert layout not in text
    text = vf.event_contract(profile)
    for key in ("instructions", "scene", "shots", "sound", "references", "supplement"):
        assert text.count("Director's " + key + " cue.") == 1
    assert "关闭原生音乐" in text and profile == saved
    assert original == vf.writing_contract(next(p for p in videoprofiles.defaults() if p["format"] == fmt))


def test_event_project_rules_keep_direction_inside_legacy_block():
    from workbench.segmentwriting import _event_project_rules
    text = _event_project_rules("## readable_v3 中文稿的固定段落\n"
        "video_zh及video_zh_version固定角色短块；同框加pair_rules的短块。保留门口的逆光。\n"
        "### 导演要求\n用低机位跟拍，车声渐远。\n## readable_v3声音完整性\n保留呼吸声。")
    assert "门口的逆光" in text and "车声渐远" in text and "呼吸声" in text
    assert "video_zh" not in text and "pair_rules" not in text


@pytest.mark.parametrize("fmt", ["h3", "happywan"])
def test_writer_keeps_quoted_text_and_never_requests_layout_from_method(fmt):
    from workbench import prompts, segmentwriting as sw, unifiedmethods, videoprofiles, videoformats
    p = next(p for p in videoprofiles.defaults() if p["id"] == fmt)
    p["supplement"] = 'The sign reads "Start from zero."'
    entries = prompts.creation_inputs(unifiedmethods.load(), "", "", "prompts", None, "按分镜写", video_profile=p)
    entries.append(dict(role="stage_contract", name="制作提醒落实", text="保留原动作；无法落实的在 notes 说明原因。"))
    text = "\n".join(e["text"] for e in sw._assembly_material(entries, p))
    assert "写英文成稿" not in text and "在 notes 说明原因" not in text
    assert 'The sign reads "Start from zero."' in text and "保留原动作" in text
    archived = videoformats.event_contract(dict(format=fmt, instructions="Use the locked scene direction."))
    assert "Use the locked scene direction." in archived and "camera movement" not in archived


def test_enabled_score_is_not_overridden_by_the_reply_example():
    from workbench import segmentwriting as sw
    spec = dict(roles=[], subjects=["room"], windows=[{}])
    guide, shape = sw._event_instructions(spec, dict(nativeMusic="on"))
    assert '"music":"None"' not in guide + shape
    assert "musical style" in guide and "musical style" in shape
    for profile in (dict(nativeMusic="off"), dict(nativeMusic="on", soundMode="off")):
        guide, shape = sw._event_instructions(spec, profile)
        assert '"music":"None"' in guide and '"music":"None"' in shape


def test_event_writer_notes_and_named_shot_use_only_their_own_reply(tmp_path, monkeypatch):
    from workbench import roleassembly
    from workbench.executors.fake import sections
    from workbench.executors.base import ExecOutcome
    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments={"G01":[4000, 5000]}, through_plan=True,
        spec_overrides=dict(videoProfileId="happywan", videoChannel="none", skipVideoGeneration=True))
    eid = case["eid"]
    monkeypatch.setattr(roleassembly, "paired", lambda _: True)
    sent = []
    def send(req):
        sent.append(req.prompt)
        if len(sent) == 1:
            spec = json.loads(sections(req.prompt)["prompt_scaffold"])["G01"]
            return ExecOutcome(True, text=json.dumps(dict(draft=dict(summary="Follow the dog.",
                uses=["The room."] * len(spec["refs"]), soundscape="Footsteps.", music="None",
                events=[dict(action="The dog waits."), dict(action="The dog turns.")]))))
        if len(sent) in (2, 4):
            return ExecOutcome(True, text="{}")
        if len(sent) == 3:
            return ExecOutcome(True, text="保留现场声音。")
        return ExecOutcome(True, text=json.dumps(dict(edits=[dict(before="The dog turns.", after="The dog sits.")])))

    def submit(goal, **kw):
        job = wb.create_task(eid, "prompts", goal, prompt_images=False, executor={"create":{"provider":"codex"}}, **kw)
        env.drain(job["runId"])
        with env.db() as db:
            run = db.execute("SELECT status,diagnostic FROM run WHERE id=?", (job["runId"],)).fetchone()
            assert run["status"] == "succeeded", tuple(run)
        return env.art(eid, "prompts")["versions"][-1]

    env.codex.script = [send] * 5
    initial = submit("起草本段")
    note = submit("仅补本段备注", base_version_id=initial["id"], prompt_segments=["G01"], prompt_notes_only=True)
    assert note["content"] == dict(initial["content"], notes="保留现场声音。")
    edited = submit("只改 " + case["plan"]["shots"][1]["id"] + " 的动作",
                    base_version_id=note["id"], prompt_segments=["G01"])
    assert edited["content"]["segments"]["G01"]["txt"] == initial["content"]["segments"]["G01"]["txt"].replace(
        "The dog turns.", "The dog sits.")
    assert edited["content"]["notes"] == note["content"]["notes"]
    assert len(sent) == 5
    for packet in sent:
        assert "rainlit hallway" not in packet and "Use these headings" not in packet
        assert "在 notes 说明原因" not in packet and "只交变化和镜头事件" not in packet
    assert "dialogue priority" in sent[0] and roleassembly.GUIDE in sent[0]
    for packet in sent[1:]:
        assert "draft is an OBJECT" not in packet and "notes 或局部补丁" not in packet
    for packet in sent[1:3]:
        assert "只交本段修改后的完整备注正文" in packet and "交 edits 数组" not in packet
    for packet in sent[3:]:
        assert "交 edits 数组" in packet and "只交本段修改后的完整备注正文" not in packet
        assert "dialogue priority" in packet and case["plan"]["shots"][1]["id"] in packet


@pytest.mark.parametrize("fmt", ["happywan", "h3_official"])
def test_assembly_material_keeps_project_and_audio_without_final_examples(fmt):
    from copy import deepcopy
    from workbench import prompts, unifiedmethods, segmentwriting

    profile = dict(format=fmt, supplement="Keep the door blue.", nativeMusic="off")
    entries = prompts.creation_inputs(unifiedmethods.load(), "", "", "prompts", None, "按本段写", video_profile=profile)
    entries.append(dict(role="project_method", name="prompts.md", text="保留角色声线和同框比例。"))
    scoped = segmentwriting.scoped_entries(entries, "s", dict(refs=[], prompt_format=fmt), {})
    before = deepcopy(scoped)
    material = segmentwriting._assembly_material(scoped, profile)
    assert scoped == before
    text = "\n".join(e["text"] for e in material)
    assert "保留角色声线和同框比例。" in text and "Keep the door blue." in text and "关闭原生音乐" in text
    assert "按本集 HappyWan 模板组织英文正文" not in text
    assert "rainlit hallway" not in text and "每段输出 txt 和 sound" not in text


@pytest.mark.parametrize("fmt", ["happywan", "h3_official"])
def test_assembly_writer_separates_legacy_rules_from_creative_constraints(fmt):
    from copy import deepcopy
    from workbench import segmentwriting as sw
    method = """## 官方 H3 英文稿
保留门口的蓝色灯光。
## readable_v3 中文稿的固定段落
video_zh及video_zh_version固定角色短块；同框加pair_rules的短块。
visual_style、motion、reference_use、cats_silent、frame_text，grid另用grid_reference。按本段适用项完整引用一次。
固定块本身不写图片序号。flex用“实际标签：角色video_zh原文”。
## readable_v3声音完整性
无对白也需本段环境底。猫的无对白从视频提示词标准.json完整引用cats_silent；保留自然呼吸和动作声。"""
    entries = [
        dict(role="project_method", name="project.md", text=method),
        dict(role="characterStandard", name="roles.json", text=json.dumps({"scope":"旧视频逐字引用zh"}, ensure_ascii=False)),
        dict(role="promptStandard", name="video.json", text=json.dumps(dict(scope="每块逐字引用一次",
             blocks=dict(motion=dict(zh="保持重量感"), cats_silent=dict(zh="猫不说话"))), ensure_ascii=False)),
        dict(role="soundStandard", name="sound.md", text="保留美式口音"),
    ]
    scoped = sw.scoped_entries(entries, "s", dict(refs=[], prompt_format=fmt), {})
    before = deepcopy(scoped)
    text = "\n".join(e["text"] for e in sw._assembly_material(scoped, dict(format=fmt)))
    assert scoped == before
    assert all(item in text for item in ("蓝色灯光","无对白也需本段环境底","自然呼吸和动作声","保持重量感","猫不说话","保留美式口音"))
    assert all(item not in text for item in ("video_zh","完整引用","逐字引用","固定块本身","readable_v3"))


def test_grouped_assembly_repair_uses_one_format_and_reuses_completed_segment(tmp_path, monkeypatch):
    from workbench import roleassembly
    from workbench.executors.fake import sections, happywan_segment_text
    from workbench.executors.base import ExecOutcome

    env = Env(tmp_path)
    wb = env.wb
    ids = [f"seg-{n:02}" for n in range(1, 9)]
    case = env.full_episode(segments={s:[4000, 5000] for s in ids}, through_plan=True,
        spec_overrides=dict(videoProfileId="happywan", videoChannel="none", skipVideoGeneration=True))
    eid = case["eid"]
    saved_video_groups(env, eid, [ids[:4], ids[4:]])
    monkeypatch.setattr(roleassembly, "paired", lambda _: True)
    sent = {ids[0]:[], ids[4]:[]}

    def writer(req):
        packet = sections(req.prompt)
        (sid, spec), = json.loads(packet["prompt_scaffold"]).items()
        shots = json.loads(packet["plan_layout"])["shots"]
        sent[sid].append(req.prompt)
        if sid == ids[4] and len(sent[sid]) <= 2:
            return ExecOutcome(True, text=happywan_segment_text(shots, spec["refs"]))
        return ExecOutcome(True, text=json.dumps({"draft": dict(
            summary="The camera follows the action.", uses=["The room layout."] * len(spec["refs"]),
            events=[dict(action="The camera pans to the door.", changes=[]) for _ in shots],
            soundscape="Footsteps on pavement.", music="None")}))

    env.codex.script = [writer] * 4
    job = wb.create_task(eid,"prompts","按本集模板起草",prompt_images=False,executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    with env.db() as db:
        run = db.execute("SELECT status,diagnostic FROM run WHERE id=?", (job["runId"],)).fetchone()
        assert run["status"] == "failed" and "seg-05" in run["diagnostic"], tuple(run)
        assert "英文逐镜事件" in run["diagnostic"] and "唯一的英文正文" not in run["diagnostic"]
        saved, = db.execute("SELECT segment,fields FROM prompt_segment_result").fetchall()
        assert saved["segment"] == ids[0]
    view = wb.episode_view(eid)
    progress = next(r["segmentProgress"] for a in view["artifacts"] for t in a["tasks"]
                    for r in t["runs"] if r["id"] == job["runId"])
    assert progress["current"] == ids[4]
    assert progress["displayId"] == view["generationPlan"]["displayIds"][ids[4]] == "seg-02"
    assert list(progress["saved"]) == [ids[0]]
    with env.db() as db:
        cursor = dict(stage="prompts", phase="draft", runId=job["runId"])
        db.execute("INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,created_at,updated_at) "
                   "VALUES('history',?,'delivery','failed',?,1,1)", (eid, json.dumps(cursor)))
    assistant = wb.continuous_view(eid)["execution"]["segmentProgress"]
    assert (assistant["current"], assistant["displayId"], assistant["done"]) == (ids[4], "seg-02", 1)
    retry = wb.retry_run(job["runId"])
    env.drain(retry["runId"])
    assert [len(sent[s]) for s in sent] == [1,3]
    with env.db() as db:
        done = db.execute("SELECT status,diagnostic FROM run WHERE id=?", (retry["runId"],)).fetchone()
        assert done["status"] == "succeeded", tuple(done)
        assert db.execute("SELECT fields FROM prompt_segment_result WHERE segment=?", (ids[0],)).fetchone()[0] == saved["fields"]
    for call in [*sent[ids[0]], *sent[ids[4]]]:
        assert "rainlit hallway" not in call and "courier's coat" not in call
        assert roleassembly.GUIDE in call and "每段写 txt 英文正文" not in call
        assert call.count(roleassembly.GUIDE) == 1
        assert "8 个事件" in call
    for correction in sent[ids[4]][1:]:
        assert "The subject moves into frame." in correction
        assert "英文逐镜事件" in correction and "英文成稿，将素材" not in correction
        assert correction.rfind("只交一个 JSON 对象") > correction.rfind("The subject moves into frame.")
        assert "保留原稿" in correction

    # A later regrouping must not change how the old failure is labelled.
    from workbench.videogroups import current, key
    with env.db() as db:
        db.execute("UPDATE app_setting SET value=? WHERE key=?",
                   (json.dumps(dict(groups=[ids[:2], ids[2:4], ids[4:]])), key(eid, current(db, eid)[0])))
    assert wb.episode_view(eid)["generationPlan"]["displayIds"][ids[4]] == "seg-03"
    assert wb.continuous_view(eid)["execution"]["segmentProgress"]["displayId"] == "seg-02"
    assert [len(sent[s]) for s in sent] == [1,3]


def test_manual_prompt_resume_same_writer_retries_only_failed_group(tmp_path, monkeypatch):
    from test_continuous_wake import run_record
    from workbench import roleassembly
    from workbench.continuous import Halt
    from workbench.executors.base import ExecOutcome
    from workbench.executors.fake import sections, happywan_segment_text

    env = Env(tmp_path)
    wb = env.wb
    ids = [f"seg-{n:02}" for n in range(1, 9)]
    eid = env.full_episode(segments={s:[4000, 5000] for s in ids}, through_plan=True,
        spec_overrides=dict(videoProfileId="happywan", videoChannel="none", skipVideoGeneration=True))["eid"]
    saved_video_groups(env, eid, [ids[:4], ids[4:]])
    monkeypatch.setattr(roleassembly, "paired", lambda _: True)
    cid = run_record(env, eid, stage="prompts", phase="draft")
    sent, during = [], []

    def write(req):
        packet = sections(req.prompt)
        (sid, spec), = json.loads(packet["prompt_scaffold"]).items()
        shots = json.loads(packet["plan_layout"])["shots"]
        sent.append(sid)
        if sid == ids[4] and sent.count(sid) >= 3:
            during.append(wb.continuous_view(eid))
            assert req.prompt.rfind(roleassembly.GUIDE) > req.prompt.rfind("The subject moves into frame.") >= 0
        if sid == ids[4] and sent.count(sid) <= 3:
            return ExecOutcome(True, text=happywan_segment_text(shots, spec["refs"]))
        return ExecOutcome(True, text=json.dumps({"draft": dict(
            summary="The camera follows the action.", uses=["The room layout."] * len(spec["refs"]),
            events=[dict(action="The camera pans to the door.", changes=[]) for _ in shots],
            soundscape="Footsteps on pavement.", music="None")}))

    env.codex.script = [write] * 6
    original = wb.create_task(eid, "prompts", "按本集模板起草", prompt_images=False,
                              executor={"create":{"provider":"codex"}})
    with pytest.raises(Halt):
        wb._continuous_execute(cid, original["runId"])
    assert sent.count(ids[0]) == 1 and sent.count(ids[4]) == 2
    with env.db() as db:
        first, = db.execute("SELECT fields FROM prompt_segment_result WHERE segment=?", (ids[0],)).fetchone()
    assert wb.restart_continuous_runs() == []
    assert len(sent) == 3
    wb.resume_continuous(cid, command_id="manual-1")
    assert sent[3:] == [ids[4]]
    assert wb._continuous_record(cid)["state"] == "failed"
    wb.resume_continuous(cid, command_id="manual-1")
    assert wb.restart_continuous_runs() == []
    assert len(sent) == 4
    # Stop at the end of the successful writer queue, before downstream creative work.
    monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_execute)
    wb.resume_continuous(cid, command_id="manual-2")
    assert sent[3:] == [ids[4], ids[4]]
    assert len(during) == 2
    for view in during:
        assert view["execution"]["segmentProgress"]["displayId"] == "seg-02"
        assert view["run"]["cursor"]["promptResumeRun"] == view["execution"]["id"]
    with env.db() as db:
        rows = db.execute("SELECT status,provider,requested_model FROM run WHERE task_id="
                          "(SELECT task_id FROM run WHERE id=?) ORDER BY rowid", (original["runId"],)).fetchall()
        assert [r["status"] for r in rows] == ["failed", "failed", "succeeded"]
        assert len({(r["provider"], r["requested_model"]) for r in rows}) == 1
        assert db.execute("SELECT fields FROM prompt_segment_result WHERE segment=?", (ids[0],)).fetchone()[0] == first


def test_progress_uses_frozen_grouping_before_revision_base(tmp_path):
    from workbench import generationids
    from workbench.storage import canonical, write_atomic

    env = Env(tmp_path)
    wb = env.wb
    def cut(ids):
        return dict(layout=dict(segments=[dict(id=sid) for sid in ids]),
                    generationMap={sid:[{}, {}] for sid in ids})

    run = dict(id="revision", base_version_id="base")
    with env.db() as db:
        db.execute("INSERT INTO app_setting VALUES(?,?)",
                   ("generation-order:base", json.dumps(cut(["seg-01","seg-05"]))))
        assert generationids.for_run(wb, db, run)["seg-05"] == "seg-02"
        resumed = wb.store.put_blob(canonical(cut(["seg-01","seg-03","seg-05"])))
        db.execute("INSERT INTO app_setting VALUES(?,?)",
                   ("prompt-resume:revision", json.dumps(dict(plan_layout=resumed))))
        assert generationids.for_run(wb, db, run)["seg-05"] == "seg-03"
        final = wb.store.put_blob(canonical(cut(["seg-01","seg-02","seg-03","seg-05"])))
        write_atomic(wb.store.run_dir(run["id"])/"grouping"/"inputs.json", canonical(dict(plan_layout=final)))
        before = db.total_changes
        assert generationids.for_run(wb, db, run)["seg-05"] == "seg-04"
        assert db.total_changes == before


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


def grouped_prompt_case(tmp_path, monkeypatch, *, paired=True,channel="none"):
    """An offline 08 -> 09 assignment. No task or asset comes from the working database."""
    from types import SimpleNamespace
    from workbench import roleassembly
    from workbench.executors.base import ExecOutcome
    from workbench.executors.fake import sections, happywan_segment_text
    env = Env(tmp_path)
    wb = env.wb
    ids = [f"seg-{n:02}" for n in range(1, 9)]
    case = env.full_episode(segments={k: [2000] * (6 if k == ids[4] else 2) for k in ids},
                            through_plan=True, spec_overrides=dict(videoProfileId="happywan",
                            videoChannel=channel, skipVideoGeneration=True))
    eid = case["eid"]
    case["plan"]["shots"][9]["action"] = "摘草帽"
    for shot in case["plan"]["shots"]:
        shot["startAssetId"]=case["img"]["versionId"]
    env.save_adopt(eid, "plan", case["plan"], "hat")
    saved_video_groups(env, eid, [ids[:4], ids[4:]])
    monkeypatch.setattr(roleassembly, "paired", lambda _: paired)
    packets = []
    def writer(req):
        packet = sections(req.prompt)
        (sid, spec), = json.loads(packet["prompt_scaffold"]).items()
        shots = json.loads(packet["plan_layout"])["shots"]
        packets.append((sid, req))
        events = [dict(action={"S10": "He yanks the hat.", "S11": 'The sign reads "LIVE CALL".'}.get(
            s["id"], f"The dog taps key {s['order']}.")) for s in shots]
        if not paired:
            return ExecOutcome(True, text=happywan_segment_text(shots, spec["refs"]))
        return ExecOutcome(True, text=json.dumps(dict(draft=dict(summary="He patrols.",
            uses=["The room."] * len(spec["refs"]), events=events, soundscape="Muffled footsteps.", music="None"))))
    def submit(goal, *, base=None, responses=(), images=False, **kw):
        env.codex.script = list(responses)
        job = wb.create_task(eid, "prompts", goal, base_version_id=base, prompt_images=images,
                             executor={"create":{"provider":"codex"}}, **kw)
        env.drain(job["runId"])
        with env.db() as db:
            run = dict(db.execute("SELECT * FROM run WHERE id=?", (job["runId"],)).fetchone())
        assert run["status"] == "succeeded", (run["status"],run["diagnostic"])
        return env.art(eid, "prompts")["versions"][-1]
    initial = submit("起草", responses=[writer]*2)
    assert sorted(s for s, _ in packets) == [ids[0], ids[4]]
    packets.clear()
    return SimpleNamespace(env=env, wb=wb, eid=eid, ids=ids, case=case, submit=submit, writer=writer,
                           packets=packets, initial=initial, sid=ids[4], base=initial["id"])


def edit_response(record, before, after):
    from workbench.executors.base import ExecOutcome
    def reply(req):
        record.append(req)
        return ExecOutcome(True, text=json.dumps(dict(edits=[dict(before=before,after=after)])))
    return reply


def test_reference_and_exclusion_do_not_expand_scope(tmp_path, monkeypatch):
    c = grouped_prompt_case(tmp_path, monkeypatch)
    old = c.initial["content"]["segments"]
    for request in ("参考第一段，只改第二段", "不要改第一段，只改第二段", "参考 seg-01，只改 seg-02"):
        c.packets.clear()
        updated = c.submit(request, base=c.base, responses=[c.writer]*2)
        assert [sid for sid, _ in c.packets] == [c.sid]
        assert updated["content"]["segments"][c.ids[0]] == old[c.ids[0]]
    c.packets.clear()
    c.submit("修改第一段和第二段", base=c.base, responses=[c.writer]*2)
    assert [sid for sid, _ in c.packets] == [c.ids[0], c.sid]


def test_allowed_windows_are_not_all_required_shots(tmp_path, monkeypatch):
    c = grouped_prompt_case(tmp_path, monkeypatch)
    old = c.initial["content"]["segments"]
    for request in ("只改原拍摄段 seg-05 中摘草帽的动作", "参考第1镜，只改第2镜", "不要改第1镜，只改第2镜"):
        calls = []
        respond = edit_response(calls, "He yanks the hat.", "He lifts the hat.")
        changed = c.submit(request, base=c.base, responses=[respond]*2, prompt_segments=[c.sid])
        assert len(calls)==1 and "交 edits 数组" in calls[0].prompt
        segments = changed["content"]["segments"]
        assert segments[c.ids[0]] == old[c.ids[0]]
        assert segments[c.sid]["txt"] == old[c.sid]["txt"].replace("He yanks the hat.", "He lifts the hat.")


def test_source_notes_never_become_shot_edits(tmp_path, monkeypatch):
    from workbench.executors.base import ExecOutcome
    c = grouped_prompt_case(tmp_path, monkeypatch)
    calls = []
    def notes(req):
        calls.append(req)
        return ExecOutcome(True,text="保留草帽的边缘。")
    changed = c.submit("只修正原拍摄段 seg-05 的备注", base=c.base, prompt_segments=[c.sid],
                       prompt_notes_only=True, responses=[notes]*2)
    assert changed["content"] == dict(c.initial["content"],notes="保留草帽的边缘。")
    assert len(calls)==1
    assert "只交本段修改后的完整备注正文" in calls[0].prompt
    assert all(t not in calls[0].prompt for t in ("交 edits 数组","draft is an OBJECT","完整 H3 英文正文"))


def test_counter_text_survives_layout_variants():
    from workbench import videoformats as vf, videoprofiles
    from copy import deepcopy
    for fmt in ("happywan", "h3"):
        p = next(x for x in videoprofiles.defaults() if x["format"]==fmt)
        p["supplement"] = 'Keep the counter visible. Start from zero. The sign reads "Start from zero."'
        p["instructions"] = p["instructions"].replace("headings in order", "headings in this order")
        p["sections"]["shots"] = p["sections"]["shots"].replace("0–2 s", "0-2 s").replace("2–4 s","2-4 s")
        p["sections"]["scene"] += "\nKeep a tally. Start from zero."
        original = deepcopy(p)
        text = vf.event_contract(p)
        assert p["supplement"] in text and "Keep a tally. Start from zero." in text
        assert all(t not in text for t in ("Use these headings", "[Shot 1]", "[Shot 2]", "rainlit hallway"))
        assert p==original


def test_named_edit_keeps_camera_direction():
    from workbench.segmentwriting import _assembly_material
    for fmt in ("happywan", "h3"):
        for targets in (["S03"], []):
            msg = "\n".join(e["text"] for e in _assembly_material([],dict(format=fmt), targets=targets))
            assert all(t in msg for t in ("反打","视线","临界","光线","声音节拍","核对动作"))
        assert "临界" not in str(_assembly_material([],dict(format=fmt),notes_only=True))


def test_historical_group_uses_dispatch_manifest(tmp_path,monkeypatch):
    from workbench import generationids as gi
    from workbench.videogroups import current, key
    c = grouped_prompt_case(tmp_path,monkeypatch)
    with c.env.db() as db:
        run = db.execute("SELECT * FROM run WHERE id=?", (c.initial["source_run_id"],)).fetchone()
        # A historical version with only its original dispatch, no separate grouping file.
        assert not (c.wb.store.run_dir(run["id"])/"grouping"/"inputs.json").exists()
        db.execute("UPDATE app_setting SET key=? WHERE key=?", ("old-order", "generation-order:"+c.base))
        db.execute("UPDATE app_setting SET value=? WHERE key=?",
                   (json.dumps(dict(groups=[c.ids[:2],c.ids[2:4],c.ids[4:]])),key(c.eid,current(db,c.eid)[0])))
        before=db.total_changes
        assert gi.for_run(c.wb,db,run)[c.sid]=="seg-02"
        assert gi.index(gi.for_version(c.wb,db,c.base))[c.sid]=="seg-02"
        assert db.total_changes==before
    assert c.wb.episode_view(c.eid)["generationPlan"]["displayIds"][c.sid]=="seg-03"
    from test_continuous_wake import run_record
    cid=run_record(c.env,c.eid,stage="prompts",phase="draft")
    count=len(c.env.codex.calls)
    # S05 originally belonged to the first generation, but now falls in the new second one.
    assert c.wb._prompt_problem_segments(cid,c.base,"S05：作用镜头有误")=={c.ids[0]}
    assert len(c.env.codex.calls)==count


def test_auto_scope_is_not_display_input(tmp_path,monkeypatch):
    from test_continuous_wake import run_record
    c=grouped_prompt_case(tmp_path,monkeypatch)
    cid=run_record(c.env,c.eid,stage="prompts",phase="draft")
    response=c.submit("修正本次提示词的具体格式或引用错误：seg-05：作用镜头有误。只返回当前请求指定段的完整内容。保留未变化窗口文字。",
                      base=c.base,prompt_segments=[c.sid],automatic_run=cid,responses=[c.writer]*2)
    assert response["content"]["segments"][c.ids[0]]==c.initial["content"]["segments"][c.ids[0]]
    assert [sid for sid,_ in c.packets]==[c.sid]
    assert "只返回当前请求指定段的完整内容" not in c.packets[0][1].prompt
    assert "保留未变化窗口文字" in c.packets[0][1].prompt
    from workbench.generationids import locate
    with pytest.raises(ValueError,match="本版没有生成段"):
        locate("改 seg-05",[dict(id=c.sid,displayId="seg-02")])


@pytest.mark.parametrize("missing", [False,True])
def test_unverified_grouping_never_falls_back_to_current_board(tmp_path,monkeypatch,missing):
    from workbench import generationids as gi
    from workbench.videogroups import project
    c=grouped_prompt_case(tmp_path,monkeypatch)
    with c.env.db() as db:
        key="generation-order:"+c.base
        original=gi.for_version(c.wb,db,c.base)
        if missing:
            db.execute("UPDATE app_setting SET key='archived-map' WHERE key=?",(key,))
            db.execute("UPDATE version SET source_run_id=NULL WHERE id=?",(c.base,))
        else:
            # A frozen order contradicts the actual original assignment.
            newer=project(c.case["plan"],[c.ids[:2],c.ids[2:4],c.ids[4:]],original["videoProfile"])
            db.execute("UPDATE app_setting SET value=? WHERE key=?",(json.dumps(newer),key))
        assert not gi.index(gi.for_version(c.wb,db,c.base))
    seen=len(c.env.codex.calls)
    job=c.wb.create_task(c.eid,"prompts","只改第二段",base_version_id=c.base,prompt_images=False,
                         executor={"create":{"provider":"codex"}})
    c.env.drain(job["runId"])
    assert len(c.env.codex.calls)==seen and not c.packets
    assert c.env.art(c.eid,"prompts")["versions"][-1]["id"]==c.base
    # An unresolved source cannot silently turn into an unscoped top-level notes edit.
    from workbench.errors import Rejected
    try:
        job=c.wb.create_task(c.eid,"prompts","只改原拍摄段 06 的备注",base_version_id=c.base,
                             prompt_images=False,executor={"create":{"provider":"codex"}})
    except Rejected as exc:
        assert "分组" in str(exc) or "原拍摄段" in str(exc)
    else:
        c.env.drain(job["runId"])
    assert len(c.env.codex.calls)==seen
    assert c.env.art(c.eid,"prompts")["versions"][-1]["id"]==c.base


def test_scoped_old_notes_use_original_cut_without_requesting_new_storyboard(tmp_path,monkeypatch):
    from workbench import generationids as gi, promptdraft
    from workbench.executors.base import ExecOutcome
    from workbench.videogroups import current, key
    c=grouped_prompt_case(tmp_path,monkeypatch)
    notes="开头保留门铃。第二段帽檐向左。结尾不变。"
    old=c.wb.save_manual(c.env.art(c.eid,"prompts")["id"],c.base,{"notes":notes},"old")["versionId"]
    with c.env.db() as db:
        db.execute("UPDATE app_setting SET value=? WHERE key=?",
                   (json.dumps(dict(groups=[c.ids[:2],c.ids[2:4],c.ids[4:]])),key(c.eid,current(db,c.eid)[0])))
        assert gi.index(gi.for_version(c.wb,db,old))[c.sid]=="seg-02"
    requested=[]
    def notes_only(req):
        requested.append(req)
        return ExecOutcome(True,text="【原句】第二段帽檐向左。\n【改句】第二段帽檐向右。")
    def no_board(*args,**kwargs):
        raise AssertionError("本次没有完整新分镜，不能据此重新组稿")
    monkeypatch.setattr(promptdraft,"draft",no_board)
    new=c.submit("只改原拍摄段 06 的备注",base=old,responses=[notes_only])
    assert len(requested)==1 and not requested[0].images
    assert "唯一定位原备注" in requested[0].prompt
    assert new["content"]==dict(c.initial["content"],notes=notes.replace("向左","向右"))
    with c.env.db() as db:
        assert gi.index(gi.for_version(c.wb,db,new["id"]))[c.sid]=="seg-02"
        assert gi.index(gi.for_version(c.wb,db,old))[c.sid]=="seg-02"


def test_each_group_keeps_its_own_shot_limits_before_dispatch(tmp_path,monkeypatch):
    c=grouped_prompt_case(tmp_path,monkeypatch)
    old=c.initial["content"]["segments"]
    calls=[]
    left=edit_response(calls,"The dog taps key 1.","He checks the lock.")
    right=edit_response(calls,"He yanks the hat.","He lifts the hat.")
    new=c.submit("只改第一段第1镜，第二段第2镜",base=c.base,responses=[left,right])
    assert len(calls)==2
    for sid,before,after in ((c.ids[0],"The dog taps key 1.","He checks the lock."),
                              (c.sid,"He yanks the hat.","He lifts the hat.")):
        assert new["content"]["segments"][sid]["txt"]==old[sid]["txt"].replace(before,after)
    count=len(c.env.codex.calls)
    for text,opts in [("只改第一段第1镜，第二段第99镜",{}),
                      ("只改第二段第2镜",dict(selection=dict(shot="S09"))),
                      ("只改第二段第2镜",dict(prompt_segments=[c.ids[0]])),
                      ("只改第一段和第二段的第2镜",{}),("只改 seg-05",{}),
                      ("只改第二段 S01",{}),("改第二段第2镜，别改第2镜",{})]:
        job=c.wb.create_task(c.eid,"prompts",text,base_version_id=c.base,prompt_images=False,
                             executor={"create":{"provider":"codex"}},**opts)
        c.env.drain(job["runId"])
        assert len(c.env.codex.calls)==count,text
        assert c.env.art(c.eid,"prompts")["versions"][-1]["id"]==new["id"]


def test_two_explicit_shots_or_sources_must_both_change(tmp_path,monkeypatch):
    from workbench.executors.base import ExecOutcome
    c=grouped_prompt_case(tmp_path,monkeypatch)
    before=c.initial["content"]["segments"][c.sid]["txt"]
    one=dict(before="The dog taps key 9.",after="He lifts his paw.")
    for request,other in (("只改第二段第1镜和第2镜",dict(before="He yanks the hat.",after="He lifts it.")),
                          ("只改原拍摄段 05 和原拍摄段 06",dict(before="The dog taps key 15.",after="He turns.")),
                          ("只改原拍摄段 05、06",dict(before="The dog taps key 15.",after="He turns."))):
        calls=[]
        def send(req):
            calls.append(req)
            return ExecOutcome(True,text=json.dumps(dict(edits=[one] if len(calls)==1 else [one,other])))
        new=c.submit(request,base=c.base,responses=[send,send])
        assert len(calls)==2
        assert new["content"]["segments"][c.sid]["txt"]==before.replace(
            one["before"],one["after"]).replace(other["before"],other["after"])


def test_number_only_failure_never_returns_to_the_writer(tmp_path,monkeypatch):
    from test_continuous_wake import run_record
    c=grouped_prompt_case(tmp_path,monkeypatch)
    cid=run_record(c.env,c.eid,stage="prompts",phase="draft")
    n=len(c.env.codex.calls)
    assert c.wb._prompt_problem_segments(cid,c.base,"本版没有生成段 seg-05，可选 seg-01、seg-02")==set()
    assert c.wb._prompt_problem_segments(cid,c.base,"seg-05：作用镜头有误")=={c.sid}
    assert len(c.env.codex.calls)==n


def test_named_original_requires_one_permitted_location_before_writing(tmp_path,monkeypatch):
    c=grouped_prompt_case(tmp_path,monkeypatch,paired=False)
    prior=c.initial["content"]["segments"][c.sid]["txt"]
    phrase="The subject moves into frame."
    assert prior.count(phrase)>1
    count=len(c.env.codex.calls)
    for wording in [phrase,"A sentence that is absent."]:
        job=c.wb.create_task(c.eid,"prompts",f"只改第二段的原句“{wording}”",base_version_id=c.base,
                             prompt_images=False,executor={"create":{"provider":"codex"}})
        c.env.drain(job["runId"])
        assert len(c.env.codex.calls)==count
        assert len(c.env.art(c.eid,"prompts")["versions"])==1
    calls=[]
    edit=edit_response(calls,phrase,"He stops.")
    saved=c.submit(f"只改第二段第2镜的原句“{phrase}”",base=c.base,responses=[edit])
    assert len(calls)==1 and "交 edits 数组" in calls[0].prompt
    first=prior.index(phrase)
    second=prior.index(phrase,first+1)
    assert saved["content"]["segments"][c.sid]["txt"]==prior[:second]+"He stops."+prior[second+len(phrase):]
    assert saved["content"]["segments"][c.ids[0]]==c.initial["content"]["segments"][c.ids[0]]


def test_unique_quoted_original_limits_edits_within_a_window(tmp_path,monkeypatch):
    c=grouped_prompt_case(tmp_path,monkeypatch)
    prior=c.initial["content"]["segments"][c.sid]["txt"]
    calls=[]
    wrong=edit_response(calls,"hat","scarf")
    right=edit_response(calls,"yanks","lifts")
    saved=c.submit("只改第二段的原句“yanks”，其他文字不变",base=c.base,responses=[wrong,right])
    assert len(calls)==2 and all("交 edits 数组" in req.prompt for req in calls)
    assert saved["content"]["segments"][c.sid]["txt"]==prior.replace("yanks","lifts")
