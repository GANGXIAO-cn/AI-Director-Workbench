"""01–06. Local orders, real editions and interrupted diagnosis, with isolated data."""
import json

import pytest

from helpers import Env
from test_saved_reply_resume import resume_queue
from workbench import effectiveversions, manuscriptscope as scope
from workbench.db import transaction
from workbench.executors.fake import STORY, draft, sections
from workbench.storage import canonical


def story_task(tmp_path, instruction):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    wb = env.wb
    doc = dict(STORY, synopsis="\r\n\r\n".join(f"车站里发生第{i}件事。" for i in range(1, 12)))
    aid = env.art(eid, "story")["id"]
    base = wb.save_manual(aid, None, doc, "original")["versionId"]
    rid = wb.create_task(eid, "story", instruction, base_version_id=base,
                         manuscript_scope={"synopsis": None})["runId"]
    return env, eid, rid, doc


def test_old_whole_field_order_is_narrowed_before_dispatch_and_in_merge(tmp_path):
    env, eid, rid, doc = story_task(tmp_path, "仅需修正第10段扳道动作。保留第3段原文。")
    before = doc["synopsis"]
    bad = before.replace("第1件事", "越界").replace("第10件事", "第一次扳道")
    good = before.replace("第10件事", "第一次扳道")
    env.codex.script = [lambda req: draft(req, synopsis=bad), lambda req: draft(req, synopsis=good)]
    env.drain(rid)
    calls = [r for r in env.codex.calls if r.run_id == rid]
    assert len(calls) == 2
    assert json.loads(sections(calls[0].prompt)["local_material"]) == {"synopsis": "车站里发生第10件事。"}
    versions = env.art(eid, "story")["versions"]
    assert len(versions) == 2 and versions[0]["content"] == doc
    assert versions[-1]["content"] == dict(doc, synopsis=good)
    assert not env.ag.calls and not env.images.sent


def test_selected_paragraph_only_preserves_all_other_text_and_separators(tmp_path):
    env, eid, rid, doc = story_task(tmp_path, "对照第3段，只改第十段。")
    env.codex.script = [lambda req: draft(req, synopsis="新的扳道动作。")]
    env.drain(rid)
    assert env.art(eid, "story")["versions"][-1]["content"] == dict(
        doc, synopsis=doc["synopsis"].replace("车站里发生第10件事。", "新的扳道动作。"))
    assert len(env.codex.calls) == 1


def test_character_order_keeps_untargeted_fields(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    wb = env.wb
    env.adopt_story(eid)
    row = dict(id="driver", name="司机", identity="衣服上有煤灰", goal="开车", behavior="转动手轮")
    aid = env.art(eid, "characters")["id"]
    base = wb.save_manual(aid, None, dict(characters=[row]), "driver")["versionId"]
    rid = wb.create_task(eid, "characters", "请仅修改司机的 identity 字段，保留原有行动路线。",
                         base_version_id=base, manuscript_scope={"characters": ["driver"]})["runId"]
    env.codex.script = [lambda req: draft(req, characters=[dict(row, goal="下车", identity="有面粉")]),
                        lambda req: draft(req, characters=[dict(id="driver", identity="有面粉")])]
    env.drain(rid)
    assert env.art(eid, "characters")["versions"][-1]["content"]["characters"] == [dict(row, identity="有面粉")]
    calls = [r for r in env.codex.calls if r.run_id == rid]
    assert len(calls) == 2
    assert json.loads(sections(calls[0].prompt)["local_material"])["characters"] == [
        dict(id="driver", identity=row["identity"])]


@pytest.mark.parametrize("stage,field,ids", [
    ("characters", "characters", ["driver", "porter"]),
    ("world", "rules", ["W01", "W05"]),
    ("treatment", "scenes", ["S03", "S05", "S06"]),
    ("script", "shootingSegments", ["seg-08", "seg-13"]),
])
def test_named_items_may_not_disappear_in_a_partial_submission(stage, field, ids):
    rows = [dict(id=i, action="原文") for i in ids]
    doc = {field: rows}
    with pytest.raises(ValueError, match=ids[-1]):
        scope.merge(stage, doc, {field: ids}, {field: [dict(rows[0], action="改过")]})
    complete = [dict(r, action="修改" + r["id"]) for r in rows]
    assert scope.merge(stage, doc, {field: ids}, {field: complete}) == {field: complete}
    assert scope.merge(stage, doc, {field: ids}, {field: complete[:-1]},
                       removed=[dict(field=field, id=ids[-1])])[field] == complete[:-1]


def test_scene_and_shooting_segment_are_separate_targets():
    doc = dict(scenes=[dict(id="S03", action="闪避")],
               shootingSegments=[dict(id="seg-08", sceneId="S03", action="闪避")])
    order = dict(scenes=["S03"], shootingSegments=["seg-08"])
    with pytest.raises(ValueError, match="shootingSegments|seg-08"):
        scope.merge("script", doc, order, {"scenes": [dict(action="向左闪避")]})
    with pytest.raises(ValueError, match="场次"):
        scope.merge("script", doc, order, dict(scenes=[dict(action="向左闪避")],
                                               shootingSegments=[dict(sceneId="S02", action="换场")]))


def test_identical_or_registration_only_reply_never_spends_a_creative_edition(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    wb = env.wb
    art = env.art(eid, "story")
    ids = []
    for i, doc in enumerate([STORY, STORY, dict(STORY, decisionNotes=[{"quote": "交接"}]),
                             dict(STORY, synopsis=STORY["synopsis"] + "完成了交接。")]):
        base = ids[-1] if ids else None
        job = wb.create_task(eid, "story", "只改梗概", base_version_id=base, command_id=str(i))
        with transaction(wb.db_path) as db:
            ids.append(wb._new_version(db, art["id"], base, "ai", doc, run_id=job["runId"]))
            wb._finish(job["runId"], "succeeded", db=db)
    with env.db() as db:
        assert effectiveversions.manuscripts(wb, db, art)[1] == [ids[0], ids[-1]]
        assert [wb._display_no(db, vid) for vid in ids] == [1, 1, 1, 2]
        # Historic stored records may predate the inheritance marker.
        db.execute("UPDATE expert_rule_item SET inherited=NULL WHERE subject=?", (art["id"],))
        assert effectiveversions.manuscripts(wb, db, art)[1] == [ids[0], ids[-1]]


def test_same_parent_registration_and_late_branch_keep_independent_numbers(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    wb = env.wb
    art = env.art(eid, "story")
    base = wb.save_manual(art["id"], None, STORY, "first")["versionId"]
    def sibling(i):
        job = wb.create_task(eid, "story", "只改梗概", base_version_id=base, command_id=f"order-{i}")
        with transaction(wb.db_path) as db:
            vid = wb._new_version(db, art["id"], base, "ai", dict(STORY, decisionNotes=[dict(quote=str(i))]),
                                  run_id=job["runId"])
            wb._finish(job["runId"], "succeeded", db=db)
            return vid
    a, b = sibling(1), sibling(2)
    manual = wb.save_manual(art["id"], base, dict(STORY, synopsis="导演另存。"), "own")["versionId"]
    late = sibling(3)
    with env.db() as db:
        assert [wb._display_no(db, vid) for vid in [base, a, b, manual, late]] == [1, 1, 1, 2, 3]
        assert late not in effectiveversions.manuscripts(wb, db, art)[1]
    assert wb._continuous_version(manual)["synopsis"] == "导演另存。"


@pytest.mark.parametrize("retelling", ["诊断不应替换原复述", None])
def test_recover_diagnosis_from_retained_raw_reply_uses_first_read(tmp_path, monkeypatch, retelling):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    env.script(eid)
    wb = env.wb
    skipped = wb.episode_view(eid)["skippedStages"].get("stress")
    if skipped:
        wb.set_optional_stage(eid, "stress", False, expected_reason=skipped)
    rid = wb.create_task(eid, "stress", "只诊断", command_id="stress")["runId"]
    folder = wb.store.run_dir(rid)
    frozen = "阿福关好抽屉。"
    (folder / "cold-read.json").write_bytes(canonical(dict(retelling=frozen)))
    reply = dict(scope="两场", diagnosis="动作成立", issues=[], options=[], productionNotes=[])
    if retelling:
        reply.update(retelling=retelling)
    (folder / "failed-result.json").write_bytes(canonical(dict(fields=reply)))
    with transaction(wb.db_path) as db:
        wb._finish(rid, "failed", reason="回包两次不符合契约", diagnostic="旧收稿", attempts=1, db=db)
    calls = [len(e.calls) for e in wb.executors.values()]
    saved = resume_queue(env, eid, rid, "stress", monkeypatch)
    from workbench.stressrouting import pending_spec_notice
    with env.db() as db:
        notice = pending_spec_notice(db, wb._kickoff(db, eid))
    assert notice.startswith("待导演确认：")
    assert saved["retelling"] == frozen and saved["diagnosis"] == reply["diagnosis"] + "\n\n" + notice
    assert [len(e.calls) for e in wb.executors.values()] == calls


@pytest.mark.parametrize("resend", [False, True])
def test_two_target_correction_cannot_overwrite_first_good_scene(tmp_path, resend):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    wb = env.wb
    before = env.art(eid, "treatment")
    base = before["adopted_version_id"]
    old = wb._continuous_version(base)
    a, b = old["scenes"]
    order = {"scenes": [a["id"], b["id"]]}
    rid = wb.create_task(eid, "treatment", "分别补两场的动作", base_version_id=base,
                         manuscript_scope=order)["runId"]
    first = dict(a, event="交接钥匙")
    last = dict(b, event="锁门")
    extra = [dict(first, event="丢弃钥匙")] if resend else []
    env.codex.script = [lambda r: draft(r, scenes=[first]), lambda r: draft(r, scenes=extra + [last])]
    env.drain(rid)
    assert [r.attempt for r in env.codex.calls if r.run_id == rid] == [1, 2]
    after = env.art(eid, "treatment")
    assert after["adopted_version_id"] == base
    assert len(after["versions"]) == len(before["versions"]) + 1
    assert after["versions"][-1]["content"] == dict(old, scenes=[first, last])


def test_separate_stress_issues_need_coverage_but_not_every_reference_scene(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    wb = env.wb
    scenes = [dict(id=f"S{i}", heading="车站", action=f"手持钥匙{i}。") for i in range(1, 5)]
    vid, _ = env.save_adopt(eid, "script", dict(scenes=scenes), "script")
    wb.open_stage(eid, "stress")
    issues = [dict(id=k, stage="script", severity="blocking", sceneIds=ids, problem="动作缺失", evidence="钥匙")
              for k, ids in [("I1", ["S1", "S2"]), ("I2", ["S3"])]]
    options = [dict(issueId=i["id"], proposal="补动作", repairScope=i["sceneIds"][0]) for i in issues]
    report, _ = env.save_adopt(eid, "stress", dict(scope="剧本", retelling="钥匙", diagnosis="缺动作",
                                                   issues=issues, options=options), "report")
    first, last = dict(scenes[0], action="交钥匙"), dict(scenes[2], action="锁门")
    env.codex.script = [lambda r: draft(r, scenes=[first]),
                        lambda r: draft(r, scenes=[last, dict(scenes[3], action="无关改动")])]
    rid = wb.start_repair_plan(eid, "report", "repair", report, {"I1": 0, "I2": 0})["runId"]
    env.drain(rid)
    assert [r.attempt for r in env.codex.calls if r.run_id == rid] == [1, 2]
    current = env.art(eid, "script")
    assert current["adopted_version_id"] == vid
    assert current["versions"][-1]["content"]["scenes"] == [first, scenes[1], last, scenes[3]]
    assert len(env.art(eid, "stress")["versions"]) == 1


def test_two_explicit_provider_switches_never_commission_second_cold_read(tmp_path):
    from test_stress_report_routing import prepare
    env, eid, _ = prepare(tmp_path)
    wb = env.wb
    aid = env.art(eid, "stress")["id"]
    rid = wb.create_task(eid, "stress", "首次审查")["runId"]
    frozen = "巡店员检查门锁。"
    (wb.store.run_dir(rid) / "cold-read.json").write_bytes(canonical({"retelling": frozen}))
    for i, provider in enumerate(("antigravity", "codex")):
        (wb.store.run_dir(rid) / "raw-response-1.txt").write_text('{"diagnosis":')
        with transaction(wb.db_path) as db:
            wb._finish(rid, "failed", reason="回包两次不符合契约", diagnostic="诊断中断", attempts=1, db=db)
        wb.save_stage_executor(aid, "review", provider, command_id=f"review-{i}")
        rid = wb.retry_run(rid, command_id=f"director:format-switch:{i}")["runId"]
        assert wb.run_manifest(rid)["manifest"]["coldRetelling"] == frozen
    env.codex.script = [lambda req: draft(req, diagnosis="动作成立", scope="一场", issues=[], options=[],
                                           productionNotes=[], retelling="后来的说法")]
    env.drain(rid)
    assert env.art(eid, "stress")["versions"][-1]["content"]["retelling"] == frozen
    assert [r.purpose for r in env.codex.calls if r.run_id == rid] == ["create"]


@pytest.mark.parametrize("resume", ["local", "switch"])
def test_unfinished_two_scene_order_keeps_completed_part_across_recovery(tmp_path, resume):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    wb = env.wb
    art = env.art(eid, "treatment")
    base = art["adopted_version_id"]
    old = wb._continuous_version(base)
    a, b = old["scenes"]
    first, last = dict(a, event="交接钥匙"), dict(b, event="锁门")
    rid = wb.create_task(eid, "treatment", "补两场", base_version_id=base,
                         manuscript_scope={"scenes": [a["id"], b["id"]]})["runId"]
    env.codex.script = [lambda r: draft(r, scenes=[first]), lambda r: draft(r, scenes=[])]
    env.drain(rid)
    assert len(env.art(eid, "treatment")["versions"]) == len(art["versions"])
    if resume == "local":
        (wb.store.run_dir(rid) / "failed-result.json").write_bytes(canonical({"fields": {"scenes": [last]}}))
    else:
        wb.save_stage_executor(art["id"], "create", "antigravity", command_id="change")
        env.ag.script = [lambda r: draft(r, scenes=[last])]
    key = "director:format-switch:1"
    child = wb.retry_run(rid, command_id=key)["runId"]
    env.drain(child)
    assert wb.retry_run(rid, command_id=key)["runId"] == child
    assert (rid == child) == (resume == "local")
    assert len([r for r in env.codex.calls if r.run_id == rid]) == 2
    assert len([r for r in env.ag.calls if r.run_id == child]) == int(resume == "switch")
    latest = env.art(eid, "treatment")
    assert len(latest["versions"]) == len(art["versions"]) + 1
    assert latest["versions"][-1]["content"] == dict(old, scenes=[first, last])
    assert latest["adopted_version_id"] == base


def test_expert_sees_named_items_even_when_only_one_changed():
    original = dict(rules=[dict(id="W1", rule="规则一"), dict(id="W2", rule="规则二")])
    order = dict(rules=["W1", "W2"])
    new = scope.merge("world", original, order, dict(rules=[dict(id="W1", rule="更新"), original["rules"][1]]))
    assert scope.progress("world", original, new, order) == dict(
        changed=["rules.W1"], unchanged=["rules.W2"], missing=[])


def test_story_anchors_have_precedence_over_references_and_do_not_guess_duplicate_quote():
    from workbench.manuscriptparts import refine
    doc = dict(synopsis="他走到车站。\n\n他想起家。\n\n他走到车站。")
    order = {"synopsis": None}
    assert refine("story", doc, order, "保留第1段", ["他想起家"]) == {"synopsis": {"paragraphs": ["2"]}}
    assert refine("story", doc, order, "改第3段", ["第3段：他走到车站"]) == {"synopsis": {"paragraphs": ["3"]}}
    with pytest.raises(ValueError, match="多段"):
        refine("story", doc, order, "只改原句", ["他走到车站"])
