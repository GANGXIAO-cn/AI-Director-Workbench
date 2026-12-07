import json
from pathlib import Path

import pytest

from helpers import Env
from workbench import deliverypage, publishing
from workbench.errors import Rejected


def test_published_music_and_handoff_use_frozen_sources(tmp_path):
    env=Env(tmp_path)
    episode=env.full_episode(segments={"G01":[8000],"G02":[7000]}, deliver=False)
    wb=env.wb
    eid=episode["eid"]
    # Explicitly opting out of the independent score still produces a frozen no-music handoff.
    prior = env.art(eid, "publish")["versions"][-1]["content"]
    env.save_adopt(eid, "publish", dict(prior, music="backup"), "explicit-no-post-music")
    artifact=env.art(eid,"publish")
    original=artifact["adopted_version_id"]
    settings=wb.compose_publish(eid,original)
    assert settings["basisFrozen"] and settings["musicState"]=="backup"
    assert [(r["segment"],r["at"]) for r in settings["cues"][:2]] == [
        ("G01","00:00.000–00:08.000"),("G02","00:08.000–00:15.000")]
    assert settings["cues"][-1]["action"].startswith("备用对位")
    assert settings["platforms"]["facebook"]["description"]==settings["platforms"]["youtube"]["description"]

    wb.save_step_config(eid,"plan",keep="完整保留阿福拉回抽屉时的表情")
    wb.create_group(episode["pid"],"夜班故事组",
                    [{"episodeId":eid,"chapter":"关门","ending":"抽屉回位","nextHook":"交接钥匙"}],shared_limits="柜台和道具位置承接",command_id="group")
    wb.mark_image(eid,episode["img"]["versionId"],"required",["S01"],requirement=dict(
        targetSegments=["G01"],reason="看清毛色和耳缘",fitness="limited",limitations="侧面仅作轮廓参考"))
    for stage in ("plan","prompts"):
        art=env.art(eid,stage)
        content=art["versions"][-1]["content"]
        where,quote=("S01",content["shots"][0]["action"]) if stage=="plan" else ("G01","阿福推回抽屉")
        content["decisionNotes"]=[dict(decision="D01",status="applied",where=where,quote=quote)]
        vid,_=env.save_adopt(eid,stage,content,"acknowledge-keep-"+stage)
    env.review_segments(vid,["G01","G02"],"requirements")
    delivery=wb.deliver(eid,"full","full-handoff")
    root=Path(delivery["path"])
    data=json.loads((root/"episode.json").read_bytes())
    hand=(root/"03_精剪交接.md").read_text()
    for phrase in ("完整保留阿福拉回抽屉时的表情","柜台和道具位置承接","看清毛色和耳缘","侧面仅作轮廓参考",
                   "采用梗概","接收说明","备用对位",original):
        assert phrase in hand
    assert wb.verify_delivery(delivery["deliveryId"])["ok"]
    files=json.loads((root/"manifest.json").read_text())["files"]
    (root/"03_精剪交接.md").write_text(hand.replace("抽屉回位","跺脚"))
    with pytest.raises(ValueError, match="精剪交接"):
        deliverypage.verify(root,data,files)
    wb.save_step_config(eid,"plan",keep="改为看清阿福的前爪")
    assert data["workbench"]["finecut"]["directions"]["keeps"][0]["text"]=="完整保留阿福拉回抽屉时的表情"

    earlier_plan=episode["plan"]
    earlier_plan["shots"][0]["duration_ms"]=9000
    earlier_plan["decisionNotes"]=[dict(decision="D02",status="applied",where="S01",quote=earlier_plan["shots"][0]["action"])]
    env.save_adopt(eid,"plan",earlier_plan,"changed-clock")
    assert wb.compose_publish(eid,original)==settings
    problems,current=wb.delivery_problems(eid)
    assert not any(p["stage"]=="publish" and "时窗" in p["problem"] for p in problems)
    assert current['cueBasis']['segments'][0]['at']=='00:00.000–00:09.000'
    assert wb.compose_publish(eid,original)==settings


def test_music_coverage_and_older_unscoped_cues():
    segments=[dict(segment="G01",at="00:00.000–00:08.000"),dict(segment="G02",at="00:08.000–00:15.000")]
    cue=dict(segment="G02",at="00:08.000",action="关门时硬停")
    with pytest.raises(Rejected,match="G01"):
        publishing.cue_rows([cue],"enabled",segments,True)
    old=dict(scene="结尾",at="00:10.000",action="渐弱")
    assert publishing.cue_rows([old],"enabled",segments,False)==[old]
    with pytest.raises(Rejected,match="使用状态"):
        publishing.cue_rows([],"unknown",segments,False)
    with pytest.raises(Rejected,match="段号"):
        publishing.cue_rows([dict(cue,segment="G09")],"enabled",segments,True)

    with pytest.raises(Rejected,match="00:08.000"):
        publishing.cue_rows([dict(cue,at="2–4秒")],"backup",segments,False)
    with pytest.raises(Rejected,match="起止时间"):
        publishing.cue_rows([dict(cue,at="开头过一会儿")],"enabled",segments,False)
    assert publishing.cue_rows([dict(cue,at="8.5–15秒")],"enabled",segments,False)[0]["action"] == "关门时硬停"
    assert publishing.cue_rows([old],"backup",segments,True,frozen=False)==[old]


def test_delayed_publish_run_and_restore_use_the_submitted_clock(tmp_path):
    env=Env(tmp_path)
    ep=env.full_episode(segments={"G01":[8000]},deliver=False)
    wb=env.wb
    eid=ep["eid"]
    art=env.art(eid,"publish")
    original=art["adopted_version_id"]
    run=wb.create_task(eid,"publish","沿用采用方案填写发布包")["runId"]
    frozen=wb.run_manifest(run)["manifest"]
    item=next(e for e in frozen["inputs"] if e["role"]=="publish_basis")
    sent=json.loads(wb.store.read_blob(item["sha256"]))
    ep["plan"]["shots"][0]["duration_ms"]=9000
    env.save_adopt(eid,"plan",ep["plan"],"different-clock")
    env.drain(run)
    with env.db() as db:
        generated = db.execute("SELECT id FROM version WHERE source_run_id=?", (run,)).fetchone()["id"]
    assert wb.compose_publish(eid,generated)["cueBasis"] == sent
    restored=wb.restore_version(original,original,"restore-before-change")["versionId"]
    assert wb.compose_publish(eid,restored)["cueBasis"] == sent
    fresh=wb.save_manual(art["id"],restored,dict(body="A different ending."),"manual")["versionId"]
    assert wb.compose_publish(eid,fresh)["cueBasis"]["segments"][0]["at"].endswith("00:09.000")


def test_legacy_project_settings_use_the_same_validation_on_save_and_read(tmp_path):
    from helpers import PUBLISH
    from workbench.db import transaction

    wb = Env(tmp_path).wb
    pid = wb.create_project("puggy", "项目发布字段")["projectId"]
    root = tmp_path / "profile"
    root.mkdir()
    (root / "publish.json").write_text(json.dumps(dict(PUBLISH, hook_emoji="🎬")))
    with transaction(wb.db_path) as db:
        db.execute("UPDATE project SET production=? WHERE id=?",
                   (json.dumps(dict(assetRoot=str(root), publishSettings="publish.json", publishCopyFormat="instrumental_v1")), pid))
    key = "publish:"+pid
    wb.put_setting(key, publishing.settings(PUBLISH))
    before = wb.publish_settings(pid)
    assert before["hook_emoji"] == "🎬" and before["copy_format"] == "instrumental_v1"
    with pytest.raises(Rejected, match="音乐字段"):
        wb.set_publish_settings(pid, dict(PUBLISH, additional_fields=[]))
    assert wb.publish_settings(pid) == before
    wb.set_publish_settings(pid, dict(PUBLISH, title_prefix="New "))
    assert wb.get_setting(key) == wb.publish_settings(pid)
    generic = wb.create_project("_template", "通用项目")["projectId"]
    wb.set_publish_settings(generic, dict(additional_fields=[]))
    assert wb.publish_settings(generic)["additional_fields"] == []


def test_instrumental_score_state_is_independent_of_native_clip_music():
    cfg = publishing.settings(dict(copy_format="instrumental_v1", hook_emoji="🐱"))
    schema = publishing.instrumental_draft_schema(cfg)
    draft = dict(title="Midnight", body="A cat arrives.", tags=[], tempoBpm=112, cues=[],
                 suno_style="4/4, banjo", suno_exclude="vocals")
    for native in (False, True):
        for music in ("enabled", "backup"):
            fields = publishing.instrumental_draft_fields(dict(draft, music=music), schema, {"segments":[{"nativeBgm":native}]})
            assert fields["music"] == music and fields["suno_style"] == "112 BPM, 4/4, banjo"
            assert "tempoBpm" not in fields
    with pytest.raises(ValueError, match="tempoBpm"):
        publishing.instrumental_draft_fields(dict(draft, music="enabled", tempoBpm="fast"), schema, {"segments":[]})


def test_puggy_episode_tags_website_and_titleless_delivery(tmp_path):
    from workbench.deliverypage_check import Page

    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("puggy")["projectId"]
    cfg = wb.publish_settings(pid)
    schema = publishing.instrumental_draft_schema(cfg)
    assert "suno_title" not in schema["properties"]
    assert "maxItems" not in schema["properties"]["tags"]
    assert "public_topics" in schema["properties"]["extraFields"]["properties"]
    episode_tags = ["western cat chase", "canyon escape", "buffalo herd", "bison trail", "western adventure", "stampede", "bison", "canyon", "wildwest", "dustcloud", "cattletrail", "cowboycat", "herd"]
    content = dict(title="Escapes the Stampede", body="The herd thunders into the canyon.",
                   tags=[" #MILO ", *episode_tags, "BISON"], extraFields=dict(public_topics="stampede, bison, dustcloud, cowboys, canyon, wildwest", facebook_topics="canyon, bison, herd, cowboycat, stampede, cattledrive"), suno_style="110 BPM, banjo", suno_exclude="vocals")
    pack = wb._compose_publish_content(content, cfg, {"segments":[]}, True)
    fields = pack["fields"]
    assert fields["tags"].split(", ") == ["puggyroom", "milo", *episode_tags]
    assert "suno_title" not in fields
    site = "https://www.puggyroom.com/"
    assert fields["body"].endswith(site)
    for platform in pack["platforms"].values():
        assert site in platform.get("description", platform.get("caption", ""))
    snapshot = deliverypage.publish_snapshot(pack)
    parsed = Page()
    parsed.feed(deliverypage.publish_html(snapshot))
    assert parsed.publish_websites == [site]
    assert next(f["text"] for f in parsed.publish_fields if f["key"] == "body") == fields["body"]
    md = deliverypage.publish_markdown("Escapes the Stampede", snapshot)
    assert "### Title" not in md and wb.import_publish_pack(pid, "publish.md", md.encode())["parseStatus"] == "parsed"


    assert pack["platforms"]["youtube"]["tags"] == ["puggyroom", "milo", *episode_tags]
    assert "western cat chase" not in pack["platforms"]["youtube"]["description"]
    assert fields["instagram_topics"] == "#canyon #bison #herd #cowboycat #stampede"
    assert "#cattledrive" in pack["platforms"]["facebook"]["description"]
    assert "#wildwest" in pack["platforms"]["youtube"]["description"]
    assert "#wildwest" not in pack["platforms"]["instagram"]["caption"]
    assert publishing.youtube_keywords(["a" * 490, "too long to fit", "cat paw"]) == ["a" * 490, "cat paw"]
    assert publishing.youtube_keywords(["a" * 491, "cat paw", "cat"]) == ["a" * 491, "cat"]
    assert len(publishing.public_topics("", ["tag" + str(i) for i in range(70)], [], "title", "#already", 60)) == 59
    assert publishing.public_topics("already, stampede, bison, canyon, dustcloud, wildwest", [], [], "#Already", "", 5) == ["stampede", "bison", "canyon", "dustcloud"]
    episode = env.full_episode(segments={"G01":[8000]}, deliver=False)
    wb.set_publish_settings(episode["pid"], cfg)
    cue = dict(segment="G01", at="00:00.000", action="野牛出现时进入")
    env.save_adopt(episode["eid"], "publish", dict(content, cues=[cue]), "release-with-site")
    delivery = wb.deliver(episode["eid"], "full", "verify-website")
    assert wb.verify_delivery(delivery["deliveryId"])["ok"]


def test_publish_format_retry_preserves_draft_and_validates_all_music_fields(tmp_path):
    from workbench.executors.base import ExecOutcome

    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments={"G01": [8000]}, through_plan=True)
    eid = case["eid"]
    vid, _ = env.save_adopt(eid, "prompts", env.prompts_for(case["plan"], case["img"]["versionId"]))
    env.review_segments(vid, ["G01"])
    wb.set_publish_settings(case["pid"], dict(copy_format="instrumental_v1", hook_emoji="🐱"))
    writer = env.role_executor(eid, "create", stage="publish")
    writer.strict_schema = False
    title = "A Pawprint on the Counter"
    body = "One pawprint gives away the night visitor."
    partial = dict(title=title, body=body, tags=["pawprint"], additionalFields={"suno_style": "quiet strings"})

    def markdown(req):
        assert '===== adopted_prompts' not in req.prompt
        assert '===== publish_basis' in req.prompt and 'tempoBpm' in req.schema["required"]
        (req.workdir.parent / "raw-response-1.txt").write_text("### Title\n" + title)
        return ExecOutcome(False, error_class="schema", diagnostic="回复不是 JSON")

    def incomplete(req):
        assert title in req.prompt and 'tempoBpm' in req.prompt and 'G01' in req.prompt
        return partial

    writer.script = [markdown, incomplete]
    rid = wb.create_task(eid, "publish", "起草发布文案")["runId"]
    wb.execute_run(rid)
    with env.db() as db:
        failure = db.execute("SELECT status, diagnostic FROM run WHERE id=?", (rid,)).fetchone()
    assert failure["status"] == "failed"
    assert all(key in failure["diagnostic"] for key in ["tempoBpm", "cues", "music", "suno_style"])

    def corrected(req):
        assert body in req.prompt and 'G01' in req.prompt and 'additionalFields' in req.prompt
        assert '===== adopted_prompts' not in req.prompt
        return dict(
            platforms=dict(
                youtube=dict(title=title, description=f"{body}\n\n#Pawprint #NightVisitor", tags="pawprint, night cat"),
                facebook=dict(title=title, description=body, topics="Pawprint NightVisitor CatStory"),
                instagram=dict(description=body, topics="Pawprint NightVisitor CatStory"),
                tiktok=dict(title=title, description=body, hashtags="#Pawprint #CatStory", tags="pawprint, night cat"),
            ),
            tempoBpm=94,
            music="enabled",
            suno_style="quiet strings",
            suno_exclude="vocals",
            cues=[dict(segment="G01", at="00:00.000–00:08.000", action="轻声进入")],
        )

    writer.script = [corrected]
    retried = wb.retry_run(rid, command_id="director-resume")["runId"]
    wb.execute_run(retried)
    with env.db() as db:
        run = db.execute("SELECT status, diagnostic FROM run WHERE id=?", (retried,)).fetchone()
        assert run["status"] == "succeeded", run["diagnostic"]
        saved = json.loads(db.execute("SELECT content FROM version WHERE source_run_id=?", (retried,)).fetchone()[0])
    assert saved["title"] == title and saved["body"] == body
    assert saved["suno_style"] == "94 BPM, quiet strings"


def test_publish_review_rejects_youtube_chapter_revision_for_vertical_but_allows_16_9(tmp_path):
    from workbench import publishreview
    from workbench.db import connect

    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments={"G01": [8000]}, deliver=False)
    eid = case["eid"]
    art = env.art(eid, "publish")
    vid = art["adopted_version_id"]
    content = dict(
        art["versions"][-1]["content"],
        platforms=dict(
            youtube=dict(title="Night Shift", description="Afu takes his first night shift.\n\n#Cat #NightShift", tags="cat, night shift"),
            facebook=dict(title="Night Shift", description="Afu takes his first night shift.", topics="Cat NightShift"),
            instagram=dict(description="Afu takes his first night shift.", topics="Cat NightShift"),
            tiktok=dict(title="Night Shift", description="Afu takes his first night shift.", hashtags="#Cat #NightShift", tags="cat"),
        ),
    )
    vid = wb.save_manual(art["id"], vid, content, "four-platforms")["versionId"]

    # Default episode is 9:16 vertical: material must explicitly expose aspectRatio and requiresYoutubeChapters=False.
    with connect(wb.db_path) as db:
        ver = dict(id=vid, content=content)
        mat_916 = publishreview.material(wb, db, "cid-1", eid, ver, {})
    assert mat_916["adoptedContext"]["aspectRatio"] == "9:16"
    assert mat_916["adoptedContext"]["requiresYoutubeChapters"] is False

    chapter_ruling = dict(
        action="revise",
        reason="YouTube 描述缺少 00:00 章节时间戳",
        fixes=[dict(
            field="platforms",
            quote="Afu takes his first night shift.",
            instruction="在 YouTube 描述中补充 00:00 章节时间戳",
        )],
    )
    # Same chapter-missing ruling must be REJECTED for 9:16 (no revision dispatched)...
    errs_916 = publishreview.validate_fixes(chapter_ruling, content, aspect_ratio="9:16")
    assert errs_916 and any("16:9" in e for e in errs_916)

    # ...and ACCEPTED for 16:9 widescreen long-form video, targeting YouTube description only.
    errs_169 = publishreview.validate_fixes(chapter_ruling, content, aspect_ratio="16:9")
    assert errs_169 == []
    assert "YouTube" in publishreview.repair_reason(chapter_ruling)

    # Verify 16:9 episode exposes requiresYoutubeChapters=True in review material.
    with env.db() as db:
        spec = json.loads(db.execute("SELECT spec FROM kickoff WHERE episode_id=?", (eid,)).fetchone()[0])
        spec["aspectRatio"] = "16:9"
        db.execute("UPDATE kickoff SET spec=? WHERE episode_id=?", (json.dumps(spec, ensure_ascii=False), eid))
        db.commit()
    with connect(wb.db_path) as db:
        mat_169 = publishreview.material(wb, db, "cid-1", eid, ver, {})
    assert mat_169["adoptedContext"]["aspectRatio"] == "16:9"
    assert mat_169["adoptedContext"]["requiresYoutubeChapters"] is True
