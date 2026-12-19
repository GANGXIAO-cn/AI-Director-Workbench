"""07 through 09. Exercise the writer, the final merge and retained replies independently."""
from copy import deepcopy
import json

import pytest

from test_batch2_local_revision import open_job, version
from test_continuous_finishing import finishing_fixture
from test_planwriting import make_shooting_episode
from test_script_image_text import _basis, _card
from test_segmentwriting import segment_text
from workbench import localrevision, planwriting, savedreply, segmentwriting
from workbench.executors.fake import draft, sections
from workbench.replyformat import document_to_internal
from workbench.stages import WRITABLE
from workbench.storage import canonical


@pytest.mark.parametrize("stage", ["asset_design", "plan"])
def test_director_names_two_items_partial_reply_keeps_the_first_one(tmp_path, stage):
    if stage == "asset_design":
        env, eid = _basis(tmp_path, expert=False)
        cards = [_card("CLOSED!"), dict(id="door", kind="scene", title="店门", description="老店门口",
                                         imagePrompt="老店的木质门框"),
                 dict(id="key", kind="prop", title="钥匙", description="钥匙", imagePrompt="一把铜钥匙")]
        vid, _ = env.save_adopt(eid, stage, dict(strategy="lightweight", assets=cards), "cards")
        field, prop = "assets", "description"
    else:
        env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
        eid = case["eid"]
        vid = env.art(eid, stage)["adopted_version_id"]
        field, prop = "shots", "action"
    wb = env.wb
    original = wb._continuous_version(vid)
    a, b, c = original[field]
    before = len(env.art(eid, stage)["versions"])
    sent = env.images.sent
    order = [a["id"], b["id"]]
    options = dict(manuscript_scope={field: order}) if stage == "asset_design" else {}
    job = wb.create_task(eid, stage, "只修改 " + " 和 ".join(order) + "。", base_version_id=vid, **options)
    one = dict(id=a["id"], **{prop: "铜钉固定门牌"})
    two = dict(id=b["id"], **{prop: "门框刷蓝漆"})
    over = dict(id=a["id"], **{prop: "覆盖已完成的修改"})
    env.codex.script = [lambda r: draft(r, **{field: [one]}), lambda r: draft(r, **{field: [over, two]})]
    env.drain(job["runId"])
    calls = [r for r in env.codex.calls if r.run_id == job["runId"]]
    assert [r.attempt for r in calls] == [1, 2]
    assert b["id"] in calls[1].prompt
    saved = json.loads(version(env, job)["content"])
    assert saved[field] == [dict(a, **one), dict(b, **two), c]
    assert env.art(eid, stage)["adopted_version_id"] == vid
    assert len(env.art(eid, stage)["versions"]) == before + 1
    assert wb._continuous_version(vid) == original and env.images.sent == sent


def test_asset_patch_inherits_original_lettering_scene_and_dependencies(tmp_path):
    env, eid = _basis(tmp_path)
    wb = env.wb
    support = dict(id="door", kind="scene", title="店门", description="老店门口", imagePrompt="老店的木质门框")
    sign = dict(_card("CLOSED!"), dependsOn=["door"], keyVisual=False)
    base, _ = env.save_adopt(eid, "asset_design", dict(strategy="lightweight", assets=[sign, support]), "cards")
    original = wb._continuous_version(base)
    job = open_job(env, eid, base, "assets", "sign", "texture")
    env.codex.script = [lambda req: draft(req, assets=[
        dict(id="sign", kind="prop", description="带黄铜钉的门牌", imagePrompt="门牌四角有黄铜钉")])]
    before = env.images.sent
    env.drain(job["runId"])
    saved = json.loads(version(env, job)["content"])
    expected = dict(original["assets"][0], description="带黄铜钉的门牌", imagePrompt="门牌四角有黄铜钉")
    assert saved["assets"] == [expected, original["assets"][1]]
    assert saved["assets"][0]["imageText"] == sign["imageText"]
    assert wb._continuous_version(base) == original
    assert env.images.sent == before
    assert env.art(eid, "asset_design")["adopted_version_id"] == base


@pytest.mark.parametrize("expert", [True, False])
def test_partial_card_with_unapproved_lettering_does_not_get_frozen(tmp_path, expert):
    env, eid = _basis(tmp_path, expert=expert)
    wb = env.wb
    sign = _card("CLOSED!")
    door = dict(id="door", kind="scene", title="店门", description="老店门口", imagePrompt="老店木框")
    key = dict(id="key", kind="prop", title="钥匙", description="钥匙", imagePrompt="一把铜钥匙")
    vid, _ = env.save_adopt(eid, "asset_design", dict(strategy="lightweight", assets=[sign, door, key]), "cards")
    job = wb.create_task(eid, "asset_design", "调整门牌、店门、钥匙的颜色", base_version_id=vid,
                         manuscript_scope={"assets": ["sign", "door", "key"]})
    assert bool(wb.run_manifest(job["runId"])["manifest"].get("scriptLettering")) == expert
    fixed = [dict(sign, description="蓝色门牌"), dict(door, description="红色门框"), dict(key, description="金色")]
    wrong = _card("UNAUTHORIZED!")
    env.codex.script = [lambda r: draft(r, assets=[wrong, fixed[2]]),
                        lambda r: draft(r, assets=[*fixed[:2], dict(key, description="错误覆盖")])]
    before = env.images.sent
    env.drain(job["runId"])
    saved = json.loads(version(env, job)["content"])["assets"]
    if expert:
        assert saved == fixed
    else:
        assert saved == [wrong, *fixed[1:]]
    assert [r.attempt for r in env.codex.calls if r.run_id == job["runId"]] == [1, 2]
    assert env.images.sent == before


def test_partial_asset_cannot_fake_a_revision_or_erase_a_provided_original():
    old = dict(id="crate", kind="prop", description="货箱", sceneIds=["S01"], sourceMode="uploaded_original",
               sourceVersionIds=["original"], productCode="sku", evidenceStatus="provided", imagePrompt="")
    scope = dict(field="assets", id="crate")
    with pytest.raises(ValueError, match="实际修改"):
        localrevision.merge(dict(assets=[old]), dict(assets=[dict(id="crate", description="货箱")]),
                            scope, {}, None, "asset_design")
    revised = localrevision.merge(dict(assets=[old]), dict(assets=[dict(id="crate", description="重货箱")]),
                                  scope, {}, None, "asset_design")
    assert revised["assets"] == [dict(old, description="重货箱")]


@pytest.mark.parametrize("request_text", [
    "不要改 SEG01，只改 SEG02。",
    "参考 SEG01_S01，修改 SEG02。",
    "只改 SEG02，SEG01 保持不变。对白里写的是“SEG01”。",
])
def test_plan_dispatch_does_not_send_the_reference_or_excluded_segment(tmp_path, request_text):
    specs = [dict(id=f"SEG0{i}", order=i, sceneId=f"S0{i}", duration_ms=5000, action=f"段落{i}") for i in (1, 2)]
    env, _, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    env.drain(wb.create_task(eid, "plan", "首版分镜")["runId"])
    base = env.art(eid, "plan")["versions"][-1]
    rid = wb.create_task(eid, "plan", request_text, base_version_id=base["id"])["runId"]
    env.drain(rid)
    assert [json.loads(sections(r.prompt)["plan_batch"])["segmentIds"]
            for r in env.codex.calls if r.run_id == rid] == [["SEG02"]]
    after = env.art(eid, "plan")["versions"][-1]["content"]
    assert [r for r in after["shots"] if r["segment"] == "SEG01"] == [
        r for r in base["content"]["shots"] if r["segment"] == "SEG01"]


def test_single_shot_request_preserves_the_other_shot_from_the_same_segment(tmp_path):
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    vid = env.art(eid, "plan")["adopted_version_id"]
    original = wb._continuous_version(vid)
    first, second, last = original["shots"]
    job = wb.create_task(eid, "plan", f"参考 {first['id']}，只改 {second['id']} 动作。", base_version_id=vid)
    def write(req):
        material = json.loads(sections(req.prompt)["local_material"])
        assert material == {"shots": [second]}
        return draft(req, shots=[dict(id=second["id"], action="举起托盘")])
    env.codex.script = [write]
    env.drain(job["runId"])
    assert json.loads(version(env, job)["content"])["shots"] == [first, dict(second, action="举起托盘"), last]
    assert len([r for r in env.codex.calls if r.run_id == job["runId"]]) == 1


def test_shot_action_cannot_move_the_shot_to_another_scene(tmp_path):
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    vid = env.art(eid, "plan")["adopted_version_id"]
    original = wb._continuous_version(vid)
    first, second, last = original["shots"]
    assert second["origin"]["scene"] == "场02"
    job = wb.create_task(eid, "plan", f"只改 {second['id']} 动作。", base_version_id=vid)
    patch = dict(id=second["id"], action="举起托盘")
    bad = dict(patch, origin=dict(scene="场01", line="阿福巡店"))
    env.codex.script = [lambda r: draft(r, shots=[bad]), lambda r: draft(r, shots=[patch])]
    env.drain(job["runId"])
    assert json.loads(version(env, job)["content"])["shots"] == [first, dict(second, **patch), last]
    assert [r.attempt for r in env.codex.calls if r.run_id == job["runId"]] == [1, 2]


def test_saved_locator_cannot_assign_a_protected_reference(tmp_path):
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    vid = env.art(eid, "plan")["adopted_version_id"]
    original = wb._continuous_version(vid)
    job = wb.create_task(eid, "plan", "参考 G01，找到挥手的镜头修改动作。", base_version_id=vid)
    rid = job["runId"]
    with env.db() as db:
        run = dict(db.execute("SELECT * FROM run WHERE id=?", (rid,)).fetchone())
        task = dict(db.execute("SELECT * FROM task WHERE id=?", (run["task_id"],)).fetchone())
    path = wb.store.run_dir(rid) / "scope"
    path.mkdir(exist_ok=True)
    first = original["shots"][0]
    (path / "result.json").write_bytes(canonical(dict(scope={"shots": [first["id"]]}, decisions=[])))
    reply = document_to_internal(run, task, {"fields": {"shots": [dict(first, action="举起托盘")]}},
                                 None, WRITABLE["plan"])
    assert wb._precheck(run, task, "draft", reply)
    assert wb._continuous_version(vid) == original
    assert not any(req.run_id == rid for req in env.codex.calls)


def test_plan_field_coverage_separates_required_from_allowed_and_keeps_joint_retime():
    before = [dict(id="s1", segment="a", action="靠近", propStates={"box": "closed"}, camera="远景")]
    fields = {"s1": ["action", "propStates", "camera"]}
    order = dict(segments=["a"], shotFields=fields, requiredShotFields={"s1": ["action", "propStates"]})
    plan = dict(segments=[dict(id="a")], shots=before)
    assert not planwriting.ruling_scope_errors(plan, order)
    assert planwriting.ruling_scope_errors(plan, dict(order, requiredShotFields={"s1": ["dialogue"]}))
    with pytest.raises(ValueError, match="propStates"):
        planwriting.patch_shot_fields(before, [dict(id="s1", action="打开箱子")], fields,
                                      required=order["requiredShotFields"])
    good = dict(id="s1", action="打开箱子", propStates={"box": "open"})
    assert planwriting.patch_shot_fields(before, [good], fields, required=order["requiredShotFields"]) == [
        dict(before[0], **good)]
    assert planwriting.patch_shot_fields(before, [dict(id="s1", action="停下")], fields) == [
        dict(before[0], action="停下")]


def test_expert_required_fields_reach_real_writer_and_final_receipt(tmp_path):
    from helpers import Env
    from test_continuous_wake import run_record

    env = Env(tmp_path)
    case = env.full_episode(segments={"SEG04": [2000, 2000, 2000]}, through_plan=True, deliver=False)
    wb, eid = env.wb, case["eid"]
    plan = deepcopy(case["plan"])
    for item in plan["shots"]:
        item.update(visibleRoles=[], propStates={})
    vid, _ = env.save_adopt(eid, "plan", plan, "scene-assets")
    original = wb._continuous_version(vid)
    shot = original["shots"][0]
    cid = run_record(env, eid, stage="plan", progressStage="plan")
    instruction = "第一镜同时补动作和箱子状态，机位可沿用。"
    fields = {shot["id"]: ["action", "propStates"]}
    detail = dict(decision="revise", segments=["SEG04"], requiredShotFields=fields,
                  shotFields={shot["id"]: ["action", "propStates", "camera"]})
    decision = wb._continuous_log(cid, "plan", "expert_judgment", vid, instruction, detail)
    job = wb.create_task(eid, "plan", instruction, base_version_id=vid, plan_segments=["SEG04"],
                         repair_decision=decision)
    first = dict(id=shot["id"], action="打开箱子")
    completed = dict(first, propStates={"box": "open"})
    env.codex.script = [lambda r: draft(r, shots=[first]), lambda r: draft(r, shots=[completed])]
    env.drain(job["runId"])
    assert [r.attempt for r in env.codex.calls if r.run_id == job["runId"]] == [1, 2]
    assert json.loads(version(env, job)["content"])["shots"] == [
        dict(shot, **completed), *original["shots"][1:]]
    assert wb._continuous_version(vid) == original


def test_assembled_plan_keeps_other_segments_and_allows_only_system_renumbering(tmp_path):
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    vid = env.art(eid, "plan")["adopted_version_id"]
    original = wb._continuous_version(vid)
    job = wb.create_task(eid, "plan", "只改第二段", base_version_id=vid, plan_segments=["G02"])
    with env.db() as db:
        run = dict(db.execute("SELECT * FROM run WHERE id=?", (job["runId"],)).fetchone())
        task = dict(db.execute("SELECT * FROM task WHERE id=?", (run["task_id"],)).fetchone())
    def submit(doc):
        return document_to_internal(run, task, {"fields": doc}, None, WRITABLE["plan"])
    updated = deepcopy(original)
    updated["shots"][-1]["action"] = "本次改动"
    assert not wb._precheck(run, task, "draft", submit(updated))
    updated["shots"][0]["action"] = "未点名的改动"
    assert wb._precheck(run, task, "draft", submit(updated))
    (wb.store.run_dir(run["id"]) / "failed-result.json").write_bytes(canonical(submit(updated)))
    assert savedreply.whole(wb, run, task, wb.run_manifest(run["id"])["manifest"]) is None
    expanded = deepcopy(original)
    expanded["shots"].insert(2, dict(expanded["shots"][1], id="new", order=3))
    planwriting.check_assembled_scope(original, expanded, {"planSegments": ["G01"]})
    assert expanded["shots"][-1] == dict(original["shots"][-1], order=4)


def prompt_task(tmp_path, *, selection=None, scoped=True):
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        return draft(req, segments={sid: dict(txt=segment_text(req, "The dog waits."), sound={})})
    env.codex.script = [write, write]
    env.drain(wb.create_task(eid, "prompts", "分两段写", prompt_images=False)["runId"])
    base = env.art(eid, "prompts")["versions"][-1]
    job = wb.create_task(eid, "prompts", "只调整指定动作", base_version_id=base["id"],
                         prompt_segments=["G01"] if scoped else None, selection=selection, prompt_images=False)
    rid = job["runId"]
    with env.db() as db:
        run = dict(db.execute("SELECT * FROM run WHERE id=?", (rid,)).fetchone())
        task = dict(db.execute("SELECT * FROM task WHERE id=?", (run["task_id"],)).fetchone())
    manifest = wb.run_manifest(rid)["manifest"]
    return env, run, task, manifest, base["content"]["segments"]


def result(run, task, segments):
    return document_to_internal(run, task, {"fields": {"segments": segments}}, None, WRITABLE["prompts"])


@pytest.mark.parametrize("scoped", [True, False])
def test_prompt_full_reply_and_saved_reply_cannot_write_another_segment(tmp_path, scoped):
    env, run, task, manifest, original = prompt_task(tmp_path, scoped=scoped)
    wb = env.wb
    directory = wb.store.run_dir(run["id"])
    if not scoped:
        (directory / "prompt-scope.json").write_bytes(canonical(["G01"]))
    changed = {sid: dict(row, txt=row["txt"].replace("waits", "stops")) for sid, row in original.items()}
    good = dict(original, G01=changed["G01"])
    assert not wb._precheck(run, task, "draft", result(run, task, good))
    assert not wb._precheck(run, task, "draft", result(run, task, {"G01": changed["G01"]}))
    for bad in (changed, {"G02": changed["G02"]}):
        invalid = result(run, task, bad)
        assert wb._precheck(run, task, "draft", invalid)
        (directory / "failed-result.json").write_bytes(canonical(invalid))
        assert savedreply.whole(wb, run, task, manifest) is None
    (directory / "failed-result.json").write_bytes(canonical(result(run, task, good)))
    assert savedreply.whole(wb, run, task, manifest)["kind"] == "draft"
    assert not [r for r in env.codex.calls if r.run_id == run["id"]]


def test_saved_prompt_unit_compares_its_own_effective_inputs(tmp_path, monkeypatch):
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    saved = []
    rid = wb.create_task(eid, "prompts", "写两段", prompt_images=False)["runId"]

    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        response = draft(req, segments={sid: dict(txt=segment_text(req, "The dog waits."), sound={})})
        if sid == "G02":
            saved.append(response)
            return draft(req, segments="{}")
        return response

    env.codex.script = [write] * 3
    env.drain(rid)
    manifest = wb.run_manifest(rid)["manifest"]
    with env.db() as db:
        run = dict(db.execute("SELECT * FROM run WHERE id=?", (rid,)).fetchone())
        task = dict(db.execute("SELECT * FROM task WHERE id=?", (run["task_id"],)).fetchone())
        basis = db.execute("SELECT basis FROM prompt_segment_progress WHERE run_id=?", (rid,)).fetchone()[0]
        unit = dict(basis=basis, segment="G02", result=saved[-1])
        for sid, expected in [("G01", True), ("G02", False), (None, True)]:
            def refreshed(wb, db, task, manifest, entries):
                updated = deepcopy(entries)
                entry = next(e for e in updated if e["role"] == "plan_layout")
                plan = json.loads(entry["text"])
                for shot in plan["shots"]:
                    if shot["segment"] == sid:
                        shot["action"] += " 改变动作"
                entry["text"] = json.dumps(plan)
                return updated
            monkeypatch.setattr(segmentwriting, "refresh_retry_inputs", refreshed)
            assert segmentwriting.reusable_reply(wb, db, run, task, manifest, unit) is expected
        assert not segmentwriting.reusable_reply(wb, db, run, task, manifest, dict(unit, basis="wrong"))


@pytest.mark.parametrize("changed", ["G01", "G02", None])
def test_real_retry_reuses_unchanged_saved_unit_and_refreshes_only_changed_inputs(tmp_path, changed):
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    saved, seen = [], []
    rid = wb.create_task(eid, "prompts", "两段提示词", prompt_images=False)["runId"]

    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        seen.append(sid)
        usable = draft(req, segments={sid:dict(txt=segment_text(req, "The dog waits."), sound={})})
        if sid == "G02" and req.run_id == rid:
            saved.append(usable)
            return draft(req, segments="{}")
        return draft(req, segments={sid:dict(txt=segment_text(req, "The dog stops."), sound={})})

    env.codex.script = [write] * 6
    env.drain(rid)
    path = wb.store.run_dir(rid) / "segment-repair.json"
    receipt = json.loads(path.read_bytes())
    assert receipt["segment"] == "G02"
    path.write_bytes(canonical(dict(receipt, previousResponse=saved[-1])))
    if changed:
        plan = deepcopy(case["plan"])
        next(s for s in plan["shots"] if s["segment"] == changed)["action"] += " 改成停步"
        env.save_adopt(eid, "plan", plan, "changed-input")
    seen.clear()
    retry = wb.retry_run(rid, command_id="recover-one")
    env.drain(retry["runId"])
    assert seen == ([changed] if changed else [])
    assert wb.retry_run(rid, command_id="recover-one") == retry
    version, = env.art(eid, "prompts")["versions"]
    assert ("The dog stops." if changed == "G02" else "The dog waits.") in version["content"]["segments"]["G02"]["txt"]
    assert not wb.adoption_gate(version["id"])["formatErrors"]


@pytest.mark.parametrize("format_name", ["h3_official", "happywan"])
def test_assembled_reply_cannot_change_other_windows_or_frozen_text(format_name):
    from test_roleassembly import example
    from workbench.promptassembly import assemble
    from workbench.segmentintake import check_revision

    spec, reply = example(format_name)
    shots = spec["assembly"]["windows"]
    original = assemble(reply, spec)
    source = original["txt"]
    if format_name == "h3_official":
        shots[0]["txtAnchor"] = source.split("[Shot 1] ")[1].splitlines()[0]
    start = source.index("hands the sign")
    bounds = (["a"], {"a"}, [{"a"}], {"a": [(start, start + len("hands the sign"))]})
    updated = source.replace("hands the sign", "shows the sign")
    check_revision(original, dict(original, txt=updated), shots, bounds)
    for bad in (updated.replace("slides", "rolls"), updated.replace("$10", "$20"), source):
        assert bad != updated
        with pytest.raises(ValueError):
            check_revision(original, dict(original, txt=bad), shots, bounds)
