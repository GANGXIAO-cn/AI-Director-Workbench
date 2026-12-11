"""Exercise the production orchestration against isolated local executors."""
import json
import pytest

from helpers import Env
from test_continuous_wake import run_record
from workbench import revisionreview
from workbench.executors.fake import directed, draft, sections


def discussion(req, **fields):
    return dict(
        draft(req),
        kind="discussion",
        changes=[],
        directorRequest="",
        reply=json.dumps(fields, ensure_ascii=False),
    )


def test_story_revisions_inherit_only_after_expert_order(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    wb = env.wb
    seen = []

    def answer(req):
        header = wb.run_manifest(req.run_id)["manifest"]
        kind = header.get("judgmentKind")
        if header["stage"] == "story" and kind:
            materials = json.loads(sections(req.prompt)["judgment_materials"])
            seen.append((kind, materials))
            if kind == "采用决定" or (kind == "返修验收" and sum(k == kind for k, _ in seen) == 1):
                return discussion(req, action="revise", manuscriptScope={"synopsis": None},
                                  reason="让观众看清收银员亲手交钥匙，交接动作清楚即可采用。")
        if header.get("manuscriptScope") == {"synopsis": None}:
            from workbench.executors.fake import STORY
            action = "收银员拿出钥匙交给阿福。" if len(seen) == 1 else "收银员把钥匙放进阿福伸出的爪子里。"
            return draft(req, synopsis=STORY["synopsis"] + action)
        return directed(req, "codex")

    env.codex.script = [answer] * 70
    result = wb.start_continuous(eid, command_id="revision-review")
    assert result["state"] == "done", result["reason"]
    story = env.art(eid, "story")
    versions = story["versions"]
    assert [kind for kind, _ in seen if kind in ("采用决定", "返修验收")] == ["采用决定", "返修验收"]
    assert [len(v["reviews"]) for v in versions] == [1, 0, 0]
    assert versions[1]["gate"]["revisionAssessment"]["decision"] == "revise"
    assert not versions[1]["gate"].get("revisionAcceptance")
    assert all("content" not in m and "issues" not in m for k, m in seen if k == "返修验收")
    last = story["adopted_version_id"]
    receipt = wb.adoption_gate(last)["effectiveRelease"]
    assert receipt["validVersions"] == [v["id"] for v in versions]
    assert receipt["effectiveCount"] == 3 and last == versions[-1]["id"]
    assert receipt["firstReviewId"] == versions[0]["gate"]["review"]["id"]
    assert receipt["baseVersionId"] == versions[-2]["id"]
    with env.db() as db:
        rec = next(r for r in wb._role_receipts(db, eid) if r["stage"] == "story")
    assert rec["review"] is None and rec["effectiveRelease"] == receipt
    manual = wb.save_manual(story["id"], last, {"notes": "导演发起另一稿"}, "manual")["versionId"]
    assert revisionreview.prepare(wb, result["id"], "story", manual) is None
    assert not wb.adoption_gate(manual).get("revisionAcceptance")


def test_scoped_plan_review_uses_actual_changes_bindings_and_only_changed_handoffs():
    def content():
        return dict(
            segments=[dict(id=f"G{i}", order=i) for i in range(1, 6)],
            shots=[
                dict(
                    id=f"S{i}{j}",
                    order=3 * i + j,
                    segment=f"G{i}",
                    action=f"动作{i}{j}",
                    origin={"scene": "scene"},
                )
                for i in range(1, 6)
                for j in range(3)
            ],
        )

    old = content()
    new = content()
    new["shots"][4]["action"] = "段中间动作改了"
    for s in new["shots"][6:]:
        s["order"] += 1
    new["shots"][11]["action"] = "第4段落幅接下一段"

    class W:
        def _plan_review_refs(self, db, eid, doc):
            return {}

        def _adopted_content(self, *args):
            return {}

    prior = revisionreview.source_basis(revisionreview.plan_units(old), {}, {})
    prior["G3"] = "这一段以前用另一张参考图"
    materials, receipt = revisionreview.plan_changes(W(), None, "eid", old, new, ["G2"], None, prior)
    assert receipt["checked"] == ["G2", "G3", "G4"]
    assert receipt["inherited"] == ["G1", "G5"]
    assert receipt["sourceOnly"] == ["G3"]
    assert receipt["handoffs"] == ["S50"]
    assert "动作10" not in json.dumps(materials, ensure_ascii=False)
    materials.update(requirements=[], directorDecisions=[])
    consult = revisionreview.consult_material(materials, dict(segments=["G2"], reason="复看段内动作"))
    assert list(consult["after"]) == ["G2"] and consult["handoffs"] == []


def test_skipped_stress_script_only_rechecks_expert_order(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    wb = env.wb
    env.adopt_story(eid)
    wb.set_optional_stage(eid, "stress", True, "本集在05审")
    cid = run_record(env, eid)
    seen = []

    def answer(req):
        kind = wb.run_manifest(req.run_id)["manifest"].get("judgmentKind")
        if kind:
            seen.append(kind)
        if kind == "采用决定":
            material = json.loads(sections(req.prompt)["judgment_materials"])
            scene = next(iter(material["writableLocations"]["scenes"]))
            return discussion(req, action="revise", manuscriptScope={"scenes": [scene]},
                              reason="仅补第一场交接动作，让交接看得懂。")
        return directed(req, "codex")

    env.codex.script = [answer] * 20
    from workbench.continuous import UserChange

    with pytest.raises(UserChange):
        wb._continuous_stage(cid, "script")
    wb._expert_repair_step(cid)
    script = env.art(eid, "script")
    assert [len(v["reviews"]) for v in script["versions"]] == [1, 0]
    assert "返修验收" in seen
    assert wb.adoption_gate(script["adopted_version_id"])["revisionAcceptance"]["firstNumber"] == 1


@pytest.mark.parametrize("handoff_only", [False, True])
def test_plan_repair_consult_uses_separate_reviewer_and_survives_handoff(tmp_path, handoff_only):
    from test_continuous_finishing import finishing_fixture
    from workbench.continuous import UserChange

    env, case, cid, _ = finishing_fixture(tmp_path, scoped=True)
    wb, eid = env.wb, case["eid"]
    art = env.art(eid, "plan")
    base = art["adopted_version_id"]
    plan = wb._continuous_version(base)
    candidate = wb.save_manual(art["id"], base, plan, "test-candidate")["versionId"]
    wb._continuous_internal_version(cid, candidate)
    seen = {}

    def respond(req):
        manifest = wb.run_manifest(req.run_id)["manifest"]
        kind = manifest.get("judgmentKind")
        if kind:
            seen[kind] = (manifest, req)
        if kind == "采用决定":
            return discussion(req, action="revise", segments=["G01"], wholeSegments=["G01"],
                              reason="第一段推开门才看得到钥匙，补推门动作即可。")
        if kind == "返修验收":
            return discussion(req, action="consult", segments=["G02" if handoff_only else "G01"], reason="请核对开门与参考图的关系。")
        if kind == "返修独审复看":
            return discussion(req, opinion="门开后钥匙可见。")
        if kind == "复看后验收":
            return discussion(req, action="adopt", reason="开门后钥匙可见，验收通过。")
        if manifest.get("repairDecision"):
            shots = plan["shots"]
            index = 1 if handoff_only else 0
            shots[index] = dict(shots[index], action="阿福推开门，露出钥匙。")
            return draft(req, shots=json.dumps(shots, ensure_ascii=False))
        return directed(req, manifest["provider"])

    for executor in wb.executors.values():
        executor.script = [respond] * 35
    with pytest.raises(UserChange):
        wb._continuous_adopt(cid, "plan", candidate)
    wb._expert_repair_step(cid)
    final = env.art(eid, "plan")["adopted_version_id"]
    assert wb.episode_view(eid)["reviewStatus"]["state"] == "专家已验收返修"
    assert wb.episode_view(eid)["productionStatus"]["review"]
    receipt = wb.adoption_gate(final)["revisionAcceptance"]
    assert receipt["checked"] == ["G01"] and receipt["inherited"] == ["G02"]
    assert receipt["localReview"][0]["opinion"] == "门开后钥匙可见。"
    expert = seen["返修验收"][1]
    assert expert.images
    if not handoff_only:
        assert "动作 3" not in expert.prompt
    else:
        packet=json.loads(sections(seen["返修独审复看"][1].prompt)["judgment_materials"])
        assert packet["segments"] == ["G02"]
        assert [edge["shot"]["id"] for edge in packet["handoffs"]] == ["S03"]
        assert [s["id"] for s in packet["after"]["G01"]["shots"]] == ["S02"]
        assert packet["imageIds"] and seen["返修独审复看"][1].images
        assert "动作 1" not in seen["返修独审复看"][1].prompt
    reviewer = seen["返修独审复看"][0]
    assert reviewer["inputs"] and reviewer["judgmentKind"] == "返修独审复看"
    assert seen["返修独审复看"][1].independent_review and not expert.independent_review
    assert reviewer["sessionMode"] == seen["返修独审复看"][1].session_mode == "ephemeral"
    with env.db() as db:
        role = json.loads(
            db.execute("SELECT executor_plan FROM task WHERE id=?", (reviewer["taskId"],)).fetchone()[0]
        )
        assert role["creationRole"] == "review"
        assert not db.execute("SELECT 1 FROM review WHERE version_id=?", (final,)).fetchone()
        assert (
            next(r for r in wb._role_receipts(db, eid) if r["stage"] == "plan")["revisionAcceptance"]
            == receipt
        )

    # Re-enter the real 08→09 path. Unrelated prompt work can stop at its own first call.
    class ReachedPrompts(Exception):
        pass

    wb._resume_prompt_candidate = lambda *a: (_ for _ in ()).throw(ReachedPrompts())
    wb._continuous_submit_review = lambda *a: pytest.fail("返修采用版重复触发整稿独审")
    with pytest.raises(ReachedPrompts):
        wb._continuous_finish_stages(cid)
    # Final delivery uses the same evidence as 08→09, including after reopening the service.
    from workbench.service import Workbench

    reopened = Workbench(wb.store.root, wb.executors, image_providers=wb.image_providers_map)
    reopened._continuous_cursor(cid, roleProtocol=1)
    reopened._continuous_submit_review = wb._continuous_submit_review

    def package_entry(*args, **kwargs):
        raise ReachedPrompts()

    reopened.deliver = package_entry
    with pytest.raises(ReachedPrompts):
        reopened._continuous_delivery(cid)


def test_concurrent_third_story_dispatch_recovers_one_task(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from workbench.db import transaction
    from workbench.executors.fake import STORY
    from workbench.effectiveversions import manuscripts

    env = Env(tmp_path)
    _, eid = env.new_episode()
    wb = env.wb
    cid = run_record(env, eid)
    aid = env.art(eid, "story")["id"]
    previous = None
    for number in (1, 2):
        job = wb.create_task(eid, "story", "历史独立稿", base_version_id=previous)
        with transaction(wb.db_path) as db:
            previous = wb._new_version(db, aid, previous, "ai", dict(STORY, title=f"夜班{number}"),
                                       run_id=job["runId"], continuous_id=cid)
            wb._finish(job["runId"], "succeeded", db=db)
    with env.db() as db:
        assert len(manuscripts(wb, db, dict(id=aid, stage="story", episode_id=eid))[1]) == 2

    def submit(key):
        return wb.create_task(eid, "story", "交接动作", base_version_id=previous, automatic_run=cid,
                              manuscript_scope={"synopsis": None}, command_id=key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(submit, ["third-one", "third-two"])
    assert first == second
    env.codex.script = [lambda req: draft(req, synopsis=STORY["synopsis"] + "阿福接过钥匙。")]
    wb.execute_run(first["runId"])
    assert submit("after-restart") == {"effectiveLimit": True}
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM task WHERE episode_id=?", (eid,)).fetchone()[0] == 3
    assert len(env.codex.calls) == 1
