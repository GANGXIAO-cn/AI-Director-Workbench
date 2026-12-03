import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workbench import finecutmedia as media, remakefinecut
from workbench.remakeapi import router as remake_router
from workbench.storage import canonical


def _make_sample_video(path: Path) -> Path:
    """Create a 10-second 2-scene synthetic MP4 with a hard cut at 5.0s and audio."""
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "color=c=0x114488:s=360x640:r=30:d=5.0",
        "-f", "lavfi", "-i", "color=c=0xcc8822:s=360x640:r=30:d=5.0",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=10.0",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
        "-map", "[v]", "-map", "2:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], check=True)
    return path


def test_all_frames_uses_source_and_resumes_only_missing_batch(tmp_path, monkeypatch):
    from workbench import remake_frames
    from workbench.errors import Rejected
    from workbench.executors.base import ExecOutcome
    from workbench.remake import RemakeStore, _two_second_intervals

    source = tmp_path / "source.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=64x32:r=4:d=3", "-c:v", "libx264", str(source)], check=True)
    calls = []

    class Reader:
        reads_images = True

        def start(self, request):
            assert not request.videos
            assert all(path.is_file() for path in request.images)
            calls.append(len(request.images))
            if len(calls) == 2:
                return ExecOutcome(False, diagnostic="Temporary error")
            return ExecOutcome(True, structured=dict(storyTheme="色块", brief="Test pattern.",
                beats=[dict(action="The pattern changes.", sound="", dialogue="")],
                characters=[], scenes=[], props=[]))

    store = RemakeStore(tmp_path)
    monkeypatch.setattr(store, "_resolve_vision_executor", lambda state: (Reader(), "fixture"))
    monkeypatch.setattr(remake_frames, "MAX_FRAMES_PER_SHEET", 2)
    state = dict(id="film_test", models={}, video=dict(path=str(source), hasAudio=True),
                 segments=[dict(id="S01", start=0.5, end=2.5, duration=2.0)])
    clips = [("S01", tmp_path / "cut-revision.mp4")]
    with pytest.raises(Rejected, match="Temporary error"):
        store._recognize_with_model(state, clips)
    store._recognize_with_model(state, clips)
    store._recognize_with_model(state, clips)
    assert calls == [3, 1, 1]
    observed = state["backgroundDescriptions"]["S01"]
    assert (observed["frameCount"], observed["sheetCount"], observed["batchCount"]) == (8, 4, 2)
    assert "未分析声音或对白" in observed["soundscape"]
    assert _two_second_intervals(2.033)[-1]["t1"] == 2.033


def test_remake_5_step_end_to_end(tmp_path, monkeypatch):
    from workbench.executors.base import ExecOutcome
    from workbench.remake import RemakeStore

    class VideoReader:
        reads_images = True
        def supports_video(self, model):
            return True

        def start(self, request):
            assert not request.videos and len(request.images) == 3
            assert all(Path(p).is_file() for p in request.images)
            return ExecOutcome(True, structured=dict(storyTheme="两段换色", brief="画面切换颜色。",
                beats=[dict(action="背景呈纯色。", sound="A tone.", dialogue="") for _ in range(3)],
                characters=[dict(origName="白猫", visualDesc="White cat", suggestedReplaceName="LEO")],
                scenes=[], props=[]))

    monkeypatch.setattr(RemakeStore, "_resolve_vision_executor", lambda *args: (VideoReader(), "fixture"))
    class Writer:
        def start(self, req):
            assert not req.images and not req.videos
            if "promptText" in req.schema["properties"]:
                text = ("subject_definitions: <Subject 1>: a tabby cat, defined by <Picture 1>.\n"
                        "summary: A cat watches.\nretention_analysis: The cat stays in view.\n"
                        "detailed_description: [Shot 1] The cat raises a paw.\n"
                        "overall_soundscape: Room tone.\nnon_diegetic_music: N/A")
                return ExecOutcome(True, structured={"promptText":text})
            assert "youtube" in req.schema["properties"]
            common=dict(title="Cat",description="The cat watches.",tags="cat",topics="Cat",hashtags="#Cat")
            return ExecOutcome(True,structured={"storyTitle":"猫",**{k:{p:common[p] for p in req.schema["properties"][k]["properties"]}
                for k in ("facebook","instagram","tiktok","youtube")}})
    monkeypatch.setattr(RemakeStore,"_resolve_role",lambda store,state,role:(Writer(),"writer") if role=="writing" else (VideoReader(),"reader"))
    app = FastAPI()
    app.include_router(remake_router(tmp_path))
    client = TestClient(app)

    video_path = _make_sample_video(tmp_path / "sample.mp4")

    # Entry: Upload video + director initial instructions + models config
    with video_path.open("rb") as fh:
        res = client.post(
            "/api/remake/sessions",
            files={"file": ("猫咪抢零食.mp4", fh, "video/mp4")},
            data={
                "projectId": "puggy",
                "projectName": "PUGGY ROOM",
                "initialInstructions": "把白猫换LEO，橘猫换MILO；第2段加上女主人坐在旁边笑着围观；蓝色塑料碗换成黄色陶瓷碗",
                "modelsJson": '{"visionModel":"gemini-video","imageProvider":"openai-images","videoChannel":"h3-ref2va"}',
            },
        )
    assert res.status_code == 200, res.text
    st = res.json()
    sid = st["id"]
    assert st["step"] == 1
    assert len(st["segments"]) >= 2
    assert len(st["cutAnalysis"]["waveform"]) == 64

    # Step 1: Manual cut adjustment -> confirm (silent background video recognition + initial asset wall)
    res_up = client.put(f"/api/remake/sessions/{sid}/segments", json={
        "segments": [
            {"start": 0.0, "end": 5.0, "label": "段 01"},
            {"start": 5.0, "end": 10.0, "label": "段 02"},
        ]
    })
    assert res_up.status_code == 200
    res_conf = client.post(f"/api/remake/sessions/{sid}/segments/confirm")
    assert res_conf.status_code == 200, res_conf.text
    st2 = res_conf.json()
    assert st2["step"] == 2
    assert len(list((tmp_path / "remake_sessions" / sid).rglob("sheet-*.jpg"))) == 6
    assert client.get(st2["assets"][0]["origClipUrl"]).content[4:8] == b"ftyp"
    assert set(st2["backgroundDescriptions"].keys()) == {"S01", "S02"}
    # Owner should be pre-added to S02 from director's initial instructions!
    assert any(a.get("isAddedRole") and "S02" in a["segments"] for a in st2["assets"])

    # Step 2: Manual asset card toggle (set char 1 to keep/unreplaced) + manually add another role
    res_patch = client.patch(f"/api/remake/sessions/{sid}/assets/asset_char_1", json={
        "patch": {"actionMode": "keep"}
    })
    assert res_patch.status_code == 200
    assert res_patch.json()["assets"][0]["boundAssetName"] == ""

    res_add = client.post(f"/api/remake/sessions/{sid}/assets/add-role", json={
        "name": "邻居大橘",
        "segments": ["S01"],
        "actionNote": "从窗外探头张望",
    })
    assert res_add.status_code == 200

    # Step 3: Build all-image Ref2VA prompts (<= 9 images, strict label isolation)
    res_p = client.post(f"/api/remake/sessions/{sid}/prompts/build")
    assert res_p.status_code == 200, res_p.text
    st3 = res_p.json()
    assert st3["step"] == 3
    for seg_id in ("S01", "S02"):
        p = st3["prompts"][seg_id]
        assert p["validation"]["ok"] is True
        assert p["validation"]["boundCount"] <= 9
        assert "<Video 1>" not in p["promptText"]

    # Step 4: Per-segment video generation & independent single-segment regenerate
    r_v1 = client.post(f"/api/remake/sessions/{sid}/videos/S01/generate")
    r_v2 = client.post(f"/api/remake/sessions/{sid}/videos/S02/generate")
    assert r_v1.status_code == 200 and r_v2.status_code == 200
    # Regenerate S02 independently -> R02, S01 stays R01
    r_v2_again = client.post(f"/api/remake/sessions/{sid}/videos/S02/generate")
    assert r_v2_again.status_code == 200
    vids = r_v2_again.json()["videos"]
    assert vids["S01"]["versionLabel"] == "R01"
    assert vids["S02"]["versionLabel"] == "R02"

    # Step 5: Fine cut with default brand large-font captions + unified 4-platform copy
    res_fc = client.post(f"/api/remake/sessions/{sid}/finecut/render", json={
        "captionStyle": "brand",
        "captions": [{"t0": 0.5, "t1": 2.5, "text": "A little *MILO*. Every day."}],
        "includeBrandOutro": False,
    })
    assert res_fc.status_code == 200, res_fc.text
    st5 = res_fc.json()
    assert st5["step"] == 5
    final = Path(st5["finecut"]["outputVideo"])
    assert final.stat().st_size > 1000
    assert st5["finecut"]["renderCheck"]["hasVideo"]
    work = final.parent / media.REMAKE_WORK
    assert (work / "cut_raw.mov").is_file()
    assert not (work / "main_mixed.mp4").exists()
    assert media.read(work / media.LEDGER)["published"]["stamp"] == media.stamp(final)
    platforms = st5["publishCopy"]["platforms"]
    assert set(platforms.keys()) == {"youtube", "facebook", "instagram", "tiktok"}
    assert platforms["youtube"]["title"] and platforms["youtube"]["description"] and platforms["youtube"]["tags"]
    assert platforms["facebook"]["description"] and platforms["facebook"]["hashtags"] and "#" not in platforms["facebook"]["hashtags"]
    assert platforms["instagram"]["title"] == "" and platforms["instagram"]["description"] and "#" not in platforms["instagram"]["hashtags"]
    assert platforms["tiktok"]["description"] and platforms["tiktok"]["hashtags"].startswith("#")

    st5["bgm"] = dict(audioPath=str(video_path), useInFinecut=True, gainDb=-14)
    (final.parent.parent / "state.json").write_bytes(canonical(st5))
    mixed = client.post(f"/api/remake/sessions/{sid}/finecut/render", json={
        "captionStyle": "off", "includeBrandOutro": False,
    })
    assert mixed.status_code == 200, mixed.text
    mix = mixed.json()["finecut"]
    assert mix["renderMix"]["audioPath"] == str(video_path)
    assert mix["renderCheck"]["hasAudio"]
    assert mix["outputVideo"] == str(final)
    assert not (work / "main_mixed.mp4").exists()


def test_remake_cleanup_waits_for_saved_result_and_keeps_unowned_media(tmp_path, monkeypatch):
    session = tmp_path / "remake_sessions" / "rmk_test"
    folder = session / "finecut"
    folder.mkdir(parents=True)
    work = remakefinecut.begin(folder)
    raw = work / "cut_raw.mov"
    changed = work / "cut_sub.mov"
    for path in (raw, changed):
        with media.generating(path, work):
            path.write_bytes(b"rendered by workbench")
    changed.write_bytes(b"replaced outside the renderer")
    unlisted = work / "main_mixed.mp4"
    legacy = folder / raw.name
    final = folder / f"{session.name}_成片.mp4"
    for path in (unlisted, legacy, final):
        path.write_bytes(b"retain")
    removed = []
    monkeypatch.setattr(Path, "unlink", lambda path: removed.append(path))

    remakefinecut.maintain(tmp_path)
    assert removed == []

    state = dict(id=session.name, finecut=dict(outputVideo=str(final), renderedAt=1, renderClips=["source.mp4"]))
    state_path = session / "state.json"
    state_path.write_bytes(canonical(state))
    remakefinecut.record_publication(work, final, rendered_at=2)
    remakefinecut.maintain(tmp_path)
    assert removed == []

    state["finecut"]["renderedAt"] = 2
    state_path.write_bytes(canonical(state))
    with media.exclusive(folder) as acquired:
        assert acquired
        remakefinecut.maintain(tmp_path)
        assert removed == []

    remakefinecut.maintain(tmp_path)
    remakefinecut.maintain(tmp_path)
    assert removed == [raw]
    assert all(path.is_file() for path in (final, unlisted, changed, legacy, state_path))


def test_compare_versions_and_adopt_only_once(tmp_path, monkeypatch):
    from workbench.remake import RemakeStore
    from workbench import remake_compare as checks
    from workbench.executors.base import ExecOutcome
    from PIL import Image

    store=RemakeStore(tmp_path)
    session,segment="compare_demo","S01"
    folder=checks.run_dir(store,session,segment,1)
    folder.mkdir(parents=True)
    clip=folder.parent/"S01_R01.mp4"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=64x32:r=4:d=2",str(clip)],check=True)
    img=tmp_path/"cat.png"
    Image.new("RGB",(8,4)).save(img)
    seg=dict(id=segment,start=0,end=2,duration=2)
    prompt="subject_definitions: <Subject 1>: cat, defined by <Picture 1>.\nsummary: A cat watches.\ndetailed_description: A cat turns."
    entry=dict(promptText=prompt,duration=2,bindings=[dict(subjectLabel="<Subject 1>",pictureLabel="<Picture 1>",name="Cat",category="character",assetId="cat",imagePath=str(img))])
    state=dict(id=session,video=dict(path=str(clip)),segments=[seg],assets=[dict(id="cat",boundImagePath=str(img))],
               videos={segment:dict(version=1,selectedVersion=1,status="done")},models={},prompts={segment:entry})
    store.save(state)
    checks.record(folder/"input.json",dict(segment=seg,prompt=entry,instructions="Keep the cat."))
    calls=[]
    class Reader:
        def start(self,r):
            assert len(r.images)==2 and not r.videos
            calls.append(("vision",r.images))
            return ExecOutcome(True,structured=dict(evidence="原片 0.5 秒有转头，结果没有。",needsChange=True))
    class Writer:
        def start(self,r):
            assert not r.images and not r.videos and prompt in r.prompt
            calls.append(("writing",[]))
            return ExecOutcome(True,structured=dict(promptText=prompt+" Add a turn.",changeNote="补转头"))
    monkeypatch.setattr(store,"_resolve_role",lambda state,r:(Reader() if r=="vision" else Writer(),r))
    monkeypatch.setattr(store,"_resolve_runninghub_account",lambda state:({"name":"test"},"fixture"))
    submitted=[]
    monkeypatch.setattr(store,"_run_h3_segment_worker",lambda *a:submitted.append(a))
    scheduled = []
    monkeypatch.setattr(checks,"schedule",lambda *args:scheduled.append(args))
    # A playable version with a frozen input stays idle, including legacy waiting reports.
    assert checks.version_report(folder,1)["status"] == "idle"
    checks.recover(store)
    checks.record(folder/"comparison.json",dict(status="waiting",version=1))
    checks.recover(store)
    checks.compare_version(store,session,segment,1)
    assert not scheduled and not calls
    checks.decide(store,session,segment,1,"start",None)
    pending = checks.read(folder/"comparison.json")
    assert pending["status"] == "queued" and pending["startedAt"] > 0
    checks.decide(store,session,segment,1,"start",None)
    assert scheduled == [(store,session,segment,1)]
    scheduled.clear()
    checks.recover(store)
    assert scheduled == [(store,session,segment,1)]
    checks.compare_version(store,session,segment,1)
    checks.compare_version(store,session,segment,1)
    assert [role for role,_ in calls]==["vision"]*3+["writing"] and not submitted
    report = checks.read(folder/"comparison.json")
    assert report["changeNote"]=="补转头" and report["startedAt"] == pending["startedAt"]
    assert report["finishedAt"] >= report["startedAt"]
    kept=checks.decide(store,session,segment,1,"keep",None)
    assert kept["prompts"][segment]==entry and not submitted
    revised=prompt+" Turn left."
    checks.decide(store,session,segment,1,"apply",revised)
    checks.decide(store,session,segment,1,"apply",revised)
    assert len(submitted)==1
    actual=checks.read(checks.run_dir(store,session,segment,2)/"input.json")
    assert "Turn left." in actual["prompt"]["promptText"]
    assert Path(actual["prompt"]["bindings"][0]["imagePath"]).read_bytes()==img.read_bytes()
    assert clip.is_file()
    # Step 2: inspection works before a prompt exists, and explicit reinspection reattaches every sheet.
    fresh=store.load(session)
    fresh["prompts"]={}
    fresh["assets"].append(dict(id="owner", origName="原片无此角色", boundAssetName="女主人",
                                isAddedRole=True, actionMode="replace", segments=[segment],
                                addedActionBySegment={segment:"靠栏杆向猫喊话","S02":"其他段专用指令"}))
    store.save(fresh)
    with img.open("rb") as stream:
        key=checks.save_image(store,session,stream)
    plan = dict(mode="answer", reply="", editQuote="", edits=[], views=[dict(segmentId=segment, question="比较姿势")])
    class Planner:
        def start(self, r):
            assert segment in r.prompt and "views" in r.schema["properties"]
            return ExecOutcome(True, structured=plan)
    monkeypatch.setattr(store,"_resolve_role",lambda state,role:(Reader() if role=="vision" else Planner(),role))
    before=len(calls)
    for turn in ("first","recheck"):
        store.chat_with_assistant(session,"比较姿势",segment,key,turn_id=turn)
    assert all(role=="vision" and paths[1].name==key+".png" for role,paths in calls[before:])
    assert len(calls)-before==6 and len(submitted)==1
    # Without a comparison image, the reader gets all original sheets in order.
    sent = []
    class SourceReader:
        def start(self, request):
            sent.extend(request.images)
            assert len(request.images) <= 3 and segment in str(request.images[0])
            assert "当前选中分段的原片" in request.prompt
            import json
            adaptation = json.loads(request.prompt.split("本段改编资料：")[1].split("\n导演的问题：")[0])
            assert adaptation["本段素材设置"][0]["本段动作要求"] == "靠栏杆向猫喊话"
            assert "其他段专用指令" not in request.prompt and "Other segment only." not in request.prompt
            if adaptation["当前提示词"]:
                assert adaptation["当前提示词"] == prompt
                assert adaptation["本段提示词绑定"][0] == {"主体":"<Subject 1>","图号":"<Picture 1>","名称":"Cat"}
            else:
                assert not adaptation["本段提示词绑定"]
            return ExecOutcome(True, structured=dict(evidence="角色转过头。", needsChange=True))
    monkeypatch.setattr(store, "_resolve_vision_executor", lambda state:(SourceReader(),"reader"))
    plan["views"][0]["question"] = "角色做了什么？"
    result = store.chat_with_assistant(session, "角色做了什么？", segment, turn_id="source")
    assert sent == [path for path, _ in checks.original_sheets(store, fresh, seg)]
    assert result["assistantChat"][-1]["viewedSegments"] == [segment] and not result["assistantChat"][-1]["imageId"]
    assert result["prompts"] == {} and len(submitted) == 1
    result["prompts"] = {segment:entry, "S02":dict(entry,promptText="Other segment only.")}
    store.save(result)
    writes = []
    def apply(state, sid, instruction):
        writes.append((sid, instruction))
        return dict(state["prompts"][sid], promptText=instruction)
    monkeypatch.setattr(store, "_apply_prompt_edit_with_model", apply)
    plan["views"] = []
    advice = store.chat_with_assistant(session, "怎么改？先别动提示词。", segment, turn_id="advice")
    assert advice["prompts"][segment] == entry and not writes
    plan.update(mode="edit", editQuote="按刚才说的改吧", edits=[dict(segmentId=segment, instruction="补转头动作")])
    for _ in range(2):
        changed = store.chat_with_assistant(session, "按刚才说的改吧", segment, turn_id="apply")
    assert writes == [(segment, "补转头动作")] and changed["prompts"]["S02"] == result["prompts"]["S02"]
    assert changed["assistantChat"][-1]["modifiedSegments"] == [segment] and len(submitted) == 1

    # A director can address multiple segments from the overview, or while reading S01.
    for sid in ("S02", "S03"):
        changed["segments"].append(dict(seg, id=sid))
    changed["prompts"]["S03"] = dict(entry, promptText="Owner watches.")
    store.save(changed)
    plan.update(editQuote="修改第一段的前面2秒提示词", edits=[dict(segmentId="S01", instruction="前两秒"),
                       dict(segmentId="S01", instruction="加人群惊叫"),
                       dict(segmentId="S03", instruction="女主人喊 MILO")])
    message = "修改第一段的前面2秒提示词，背景中应该有人群惊慌尖叫的声音，第三段提示词应该有女主人喊MILO的名字"
    for context in (None, segment):
        updated = store.chat_with_assistant(session, message, context, turn_id=f"multiple-{context}")
        assert updated["assistantChat"][-1]["modifiedSegments"] == ["S01", "S03"]
        assert updated["prompts"]["S01"]["promptText"] == "前两秒\n加人群惊叫"
        assert updated["prompts"]["S03"]["promptText"] == "女主人喊 MILO"
        assert updated["prompts"]["S02"] == changed["prompts"]["S02"]
        assert len(submitted) == 1
    seen = []
    def inspect(store, state, seg, image, question, turn_id):
        seen.append((seg["id"], image.name))
        return "已查看画面"
    monkeypatch.setattr(checks, "inspect_assistant_segment", inspect)
    plan.update(mode="answer", edits=[], views=[dict(segmentId="S03", question="对比站位")])
    viewed = store.chat_with_assistant(session, "与第三段原片对比", segment, key, turn_id="other")
    assert seen == [("S03", key+".png")] and viewed["assistantChat"][-1]["modifiedSegments"] == []


def test_remake_recovers_accepted_call_and_reuses_completion_after_cancel_race(tmp_path, monkeypatch):
    import json
    from workbench import remake_dispatch
    from workbench.executors import responses_api
    from workbench.executors.base import ExecOutcome, ExecRequest
    from workbench.remake import RemakeStore
    from workbench.errors import Rejected
    from types import SimpleNamespace

    posted=[]
    class Engine:
        name="api:example"
        def config(self): return {"binding":"original"}
        def key(self,config): return "test"
        def start(self,r):
            posted.append(r.attempt)
            (r.workdir/f"api-dispatch-{r.attempt}.json").write_bytes(canonical(dict(
                provider=self.name,model=r.model,binding="original",responseId="resp_example",api="responses",
                attempt=r.attempt,state="submitted",responseStatus="in_progress")))
            return ExecOutcome(False,error_class="pending")
    engine=Engine()
    store=RemakeStore(tmp_path,SimpleNamespace(executors={engine.name:engine}))
    state=dict(id="rmk_recover",models={})
    work=store._dir(state["id"])/"vision_run"/"S03"/"all-frames"/"batch-1-130"/"work"
    req=ExecRequest("S03","create","draft","observe",None,"ephemeral",work,model="visual")
    assert not remake_dispatch.dispatch(store,state,"vision",engine,req).ok
    lookups=[]
    def retrieve(req,prior,key):
        lookups.append(prior["responseId"])
        if len(lookups)==1:
            return ExecOutcome(False,error_class="pending")
        prior.update(state="returned",responseStatus="completed")
        (work/"api-dispatch-1.json").write_bytes(canonical(prior))
        (work.parent/"raw-response-1.txt").write_text('{"seen":true}')
        return ExecOutcome(True,structured={"seen":True})
    monkeypatch.setattr(responses_api,"retrieve_background",retrieve)
    assert not remake_dispatch.dispatch(store,state,"vision",engine,req).ok
    remake_dispatch.cancel_pending(store,state["id"])
    assert remake_dispatch.dispatch(store,state,"vision",engine,req).structured=={"seen":True}
    assert posted==[1] and lookups==["resp_example","resp_example"]
    path=work/"api-dispatch-1.json"
    receipt=json.loads(path.read_bytes())
    receipt.update(state="submitted",responseId=None)
    path.write_bytes(canonical(receipt))
    with pytest.raises(Rejected,match="待核对"):
        remake_dispatch.dispatch(store,state,"vision",engine,req)
    assert posted==[1]


@pytest.mark.parametrize("complete", [True, False])
def test_comparison_follows_only_accepted_receipt(tmp_path, monkeypatch, complete):
    from workbench import remake_dispatch
    from workbench.executors import responses_api
    from workbench.executors.base import ExecOutcome, ExecRequest
    from workbench.remake import RemakeStore

    calls = []
    class Reader:
        name = "api:test"
        def config(self): return {}
        def key(self, config): return "test"
        def start(self, request):
            calls.append("submit")
            marker = dict(api="responses", responseId="resp_existing", provider=self.name,
                          state="submitted", model=request.model)
            (request.workdir / "api-dispatch-1.json").write_bytes(canonical(marker))
            return ExecOutcome(False, error_class="submission_unknown")

    def retrieve(request, receipt, key):
        calls.append(receipt["responseId"])
        if complete and len(calls) == 3:
            receipt.update(state="returned", responseStatus="completed")
            (request.workdir / "api-dispatch-1.json").write_bytes(canonical(receipt))
            return ExecOutcome(True, structured={"evidence":"已对照"})
        return ExecOutcome(False, error_class="pending")

    clock = iter([0, 0, 599, 601])
    monkeypatch.setattr(remake_dispatch,"monotonic",lambda:next(clock))
    monkeypatch.setattr(remake_dispatch,"sleep",lambda _:None)
    monkeypatch.setattr(responses_api,"retrieve_background",retrieve)
    store = RemakeStore(tmp_path)
    req = ExecRequest("pair-3","create","draft","比较",None,"ephemeral",tmp_path/"work",
                      model="vision",follow_background_receipt=True)
    result = remake_dispatch.dispatch(store, {"models":{}}, "vision", Reader(), req)
    assert result.ok == complete
    if not complete:
        assert result.error_class == "pending" and "原任务编号" in result.diagnostic
    assert calls == ["submit","resp_existing","resp_existing"]


@pytest.mark.parametrize("frames,batch_images",[(450,[3]),(451,[3,1])])
def test_actual_long_segment_batch_boundary(tmp_path,frames,batch_images):
    from workbench.remake_frames import analyze_frames
    from workbench.executors.base import ExecOutcome
    source=tmp_path/"original.mp4"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=64x32:r=30",
                    "-frames:v",str(frames),str(source)],check=True)
    sent=[]
    def dispatch(prompt,images,work):
        assert all(p.is_file() for p in images)
        sent.append(len(images))
        return ExecOutcome(True,structured=dict(beats=[dict(action="Colors move.")],brief="Colors",
                                                    storyTheme="颜色",characters=[],scenes=[],props=[]))
    result=analyze_frames(source,0,frames/30+0.001,tmp_path/"read",[dict(t0=0,tag="start")],{},"",dispatch)
    assert result["frameCount"]==frames and sent==batch_images


def test_remake_switches_reader_after_unknown_legacy_requests(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from workbench import remake_dispatch
    from workbench.errors import Rejected
    from workbench.executors.base import ExecOutcome
    from workbench.remake import RemakeStore

    class Reader:
        name = "api:gemini"
        reads_images = True
        def config(self):
            return {"binding": self.name + "-key"}
        def start(self, req):
            assert self.name == "api:openai" and req.images and not req.videos
            posted.append(req.workdir)
            return ExecOutcome(True, structured=dict(storyTheme="猫",brief="A cat.",characters=[],scenes=[],props=[],
                beats=[dict(action="The cat turns.",sound="",dialogue="")]),usage={"input_tokens":100})
    store = RemakeStore(tmp_path)
    reader = Reader()
    posted = []
    source = tmp_path/"source.mp4"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=64x32:r=4:d=3",str(source)],check=True)
    state = dict(id="old_r05",models={},video=dict(path=str(source),hasAudio=False),segments=[])
    clips,files = [],{}
    monkeypatch.setattr(store,"_resolve_vision_executor",lambda state:(reader,"gemini-flash" if reader.name=="api:gemini" else "gpt"))
    for i in range(3):
        sid = f"S0{i+1}"
        state["segments"].append(dict(id=sid,start=i,end=i+1,duration=1))
        clips.append((sid,tmp_path/(sid+".mp4")))
        directory=store._dir(state["id"])/"vision_run"/sid
        receipt=dict(remake_dispatch.reading_connection(reader,"gemini-flash"),state="submitted",status=503 if i<2 else None,attempt=1)
        legacy=directory/("a"*32)/"work"/"api-dispatch-1.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(canonical(receipt))
        files[legacy]=legacy.read_bytes()
        # A newer unscoped full-frame batch can also have an unanswered request.
        work=directory/"all-frames"/"batch-1-4"/"work"
        work.mkdir(parents=True)
        for filename in ("remake-call.json","api-dispatch-1.json"):
            p=work/filename
            p.write_bytes(canonical(receipt))
            files[p]=p.read_bytes()
    with pytest.raises(Rejected,match="0/3.*503.*未收到 HTTP 状态码"):
        store._recognize_with_model(state,clips)
    assert not posted
    reader.name="api:openai"
    store._recognize_with_model(state,clips)
    assert len(posted)==3 and all(work/"remake-call.json" not in files for work in posted)
    assert all(obs["batchUsage"]==[{"input_tokens":100}] for obs in state["backgroundDescriptions"].values())
    assert all(p.read_bytes()==data for p,data in files.items())


def test_localize_saved_asset_names_and_observations_preserves_prompt_and_bindings(tmp_path, monkeypatch):
    from workbench import remake_language
    from workbench.executors.base import ExecOutcome
    from workbench.remake import RemakeStore

    store = RemakeStore(tmp_path)
    design = "Use a slim matte-charcoal phone with a red recording button."
    english = "A slim charcoal smartphone with a red recording button."
    state = dict(id="film_legacy", step=2, models={}, assets=[
        dict(id="phone", category="prop", origName="Recording smartphone", title="道具 · Recording smartphone",
             boundAssetName=design[:24], boundAssetNote="差异化方案：" + design, actionMode="generate", promptDesc=english),
        dict(id="cat", category="character", origName="橘猫", title="橘猫 → MILO", boundAssetName="MILO",
             boundLibraryId="milo", actionMode="replace", promptDesc="MILO in a yellow shirt")],
        backgroundDescriptions={"S01": dict(brief="A phone records.", lines=["At 00:00.000-00:02.000: A phone records."],
             intervals=[dict(tag="At 00:00.000-00:02.000:", t0=0, t1=2)],
             soundscape="Source has audio; frame-only analysis did not hear sound or dialogue.")})
    store.save(state)
    calls = []
    translations = {"A phone records.": "手机正在录像。", "Recording smartphone": "拍摄用手机",
                    design: "采用炭灰色薄机身，搭配红色录像键。"}

    def respond(state, role, executor, req):
        import json
        assert role == "writing" and not req.images and not req.videos
        items = json.loads(req.prompt.split("\n")[-1])
        calls.append(items)
        return ExecOutcome(True, structured={key:translations[value] for key,value in items.items()})

    monkeypatch.setattr(store, "_resolve_role", lambda state,role:(object(),"test-writer"))
    monkeypatch.setattr(store, "_model_call", respond)
    updated = remake_language.localize_saved(store, state)
    phone, cat = updated["assets"]
    assert phone["boundAssetName"] == phone["origName"] == "拍摄用手机"
    assert phone["title"] == "道具 · 拍摄用手机"
    assert phone["boundAssetNote"].endswith(translations[design])
    assert phone["promptDesc"] == english and phone["actionMode"] == "generate"
    assert cat == state["assets"][1]
    assert updated["backgroundDescriptions"]["S01"]["lines"] == ["00:00.000-00:02.000: 手机正在录像。"]
    assert remake_language.localize_saved(store, updated) == updated and len(calls) == 1
