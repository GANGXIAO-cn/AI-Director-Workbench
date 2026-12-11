"""Continuity decisions use delivered evidence and remain expert-owned."""
import copy
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

from workbench import videoplan, videosegment, videoreview, videojoin, h3rework
from workbench.storage import canonical, file_sha256, sha256_bytes
from workbench.videoqueue import VideoQueue


def independent(s):
    return dict(target=s, decision="独立生成", reason="本段已绑定标准素材", dependencies=[])


def dependent(s="B"):
    return dict(target=s, decision="等待来源", reason="需要实际终态", dependencies=[dict(
        source="A", slot=2, note="同一道具外形已有参考，但此处必须继承实际断裂状态",
        shots=["S2"], insufficient="标准图没有断裂状态", impact="观众会误以为物品恢复完整")])


@pytest.fixture
def planning(monkeypatch):
    slots = {s: [dict(name="身份图", protected=True)] for s in "ABCD"}
    docs = {"交接来源/剧本.json": dict(shootingSegments=[dict(id=s) for s in slots]),
            "交接来源/制作方案.json": dict(shots=[dict(id="S2", segment="B")]),
            "episode.json": dict(segments=[])}
    monkeypatch.setattr(videoplan, "material", lambda *_: (slots, docs.__getitem__))
    return slots, docs


def test_planner_preserves_completed_decisions_when_one_segment_missing(tmp_path, monkeypatch, planning):
    calls = []
    def start(req):
        calls.append(req.prompt)
        decisions = [independent("A"), dependent(), independent("C")] if len(calls) == 1 else [independent("D")]
        return SimpleNamespace(ok=True, structured=dict(decisions=decisions))
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, None))
    deps = videoplan.plan(tmp_path, "d", tmp_path)
    assert len(calls) == 2 and "只补齐其余段" in calls[1]
    assert len(deps) == 1 and deps[0]["required"] and deps[0]["target"] == "B"
    assert "同一道具外形" in deps[0]["note"]  # No semantic keyword deletion.
    saved = json.loads((tmp_path / "continuity-plan.json").read_text())
    assert [d["target"] for d in saved["decisions"]] == list("ABCD")
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: pytest.fail("restart must reuse decision"))
    assert videoplan.plan(tmp_path, "d", tmp_path) == deps


def test_legacy_plan_is_not_rejudged_on_upgrade(tmp_path, monkeypatch, planning):
    deps = [dict(source="A", target="B", slot=2, note="旧决定", seconds=None)]
    path = tmp_path / "continuity-plan.json"
    path.write_text(json.dumps(dict(hash="old-algorithm", dependencies=deps)))
    original = path.read_bytes()
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: pytest.fail("old plan must remain frozen"))
    assert videoplan.plan(tmp_path, "d", tmp_path) == deps
    assert path.read_bytes() == original


def test_invalid_segment_does_not_discard_valid_siblings(tmp_path, monkeypatch, planning):
    calls = []
    def start(req):
        calls.append(req.prompt)
        reply = [independent("A"), independent("C"), independent("D"), dict(target="B")] if len(calls) == 1 else [dependent()]
        return SimpleNamespace(ok=True, structured=dict(decisions=reply))
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, None))
    assert videoplan.plan(tmp_path, "d", tmp_path)[0]["target"] == "B"
    assert "只补齐其余段" in calls[1]


def test_planning_failure_resumes_only_unfinished_segments(tmp_path, monkeypatch, planning):
    calls = []
    def start(req):
        calls.append(req.prompt)
        reply = [independent(s) for s in "ACD"] if len(calls) == 1 else [] if len(calls) == 2 else [dependent()]
        return SimpleNamespace(ok=True, structured=dict(decisions=reply))
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, None))
    with pytest.raises(videoplan.RetryablePlanError): videoplan.plan(tmp_path, "d", tmp_path)
    assert not (tmp_path / "continuity-plan.json").exists()
    assert videoplan.plan(tmp_path, "d", tmp_path)[0]["target"] == "B"
    assert "只补齐其余段" in calls[2] and len(calls) == 3


@pytest.mark.parametrize("change", ["missing", "duplicate", "wrong_shot", "independent_with_dependency"])
def test_decision_coverage_and_structure(planning, change):
    slots, docs = planning
    context, _ = videoplan.plan_context(slots, docs.__getitem__, {})
    decisions = [independent("A"), dependent(), independent("C"), independent("D")]
    if change == "missing": decisions.pop()
    if change == "duplicate": decisions.append(independent("A"))
    if change == "wrong_shot": decisions[1]["dependencies"][0]["shots"] = ["S99"]
    if change == "independent_with_dependency": decisions[1]["decision"] = "独立生成"
    _, errors = videoplan.checked_decisions(slots, context, decisions)
    assert errors


def make_delivery(tmp_path, indexed=True, observed=True):
    root = tmp_path / "delivery"
    root.mkdir()
    episode = dict(assets=[dict(id="mirror", type="image", name="小镜子", category="prop")],
        segments=[dict(id="A", prompt="prompt.txt", references=[dict(asset_id="mirror", label="图1",
            upload_order=1, role="只提供镜框外形", shots=["S1"])])])
    episode["segments"].append(dict(id="B", prompt="prompt.txt", references=[]))
    packet_path = "逐镜引用/001/逐镜引用.json"
    if indexed:
        episode["workbench"] = dict(shotReferencePackets={"A": packet_path})
    binding = dict(asset_id="mirror")
    if observed:
        binding["visual_review"] = dict(observed="无底座，薄边框", prominent_props={"mirror": "完整"})
    files = {
        "episode.json": canonical(episode), "prompt.txt": b"<Picture 1> supplies the frame shape.\nNo reference here.",
        packet_path: canonical(dict(segments=[dict(id="A", references=[binding])])),
        "交接来源/剧本.json": canonical(dict(shootingSegments=[dict(id="A", action="举镜")])),
        "交接来源/制作方案.json": canonical(dict(segments=[dict(id="A", purpose="看清镜框", omit="拿起过程")],
            shots=[dict(id="S1", segment="A", propStates={"mirror": "倾斜"})])),
    }
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    manifest = dict(deliveryId="d", scope="full", files={p: sha256_bytes(b) for p, b in files.items()})
    (root / "manifest.json").write_bytes(canonical(manifest))
    with sqlite3.connect(tmp_path / "workbench.sqlite") as db:
        db.execute("CREATE TABLE delivery(id,relpath,manifest_hash,state)")
        db.execute("INSERT INTO delivery VALUES(?,?,?,?)", ("d", "delivery", sha256_bytes(canonical(manifest)), "deliverable"))
    return root / packet_path


@pytest.mark.parametrize("indexed,observed", [(True, True), (True, False), (False, False)])
def test_material_uses_actual_bound_reference_and_observation(tmp_path, indexed, observed):
    make_delivery(tmp_path, indexed, observed)
    slots, read = videoplan.material(tmp_path, "d")
    expected = dict(observed="无底座，薄边框", prominent_props={"mirror": "完整"}) if observed else {}
    assert slots["A"][0]["observation"] == expected
    assert slots["A"][0]["shots"] == ["S1"]
    assert slots["B"] == []
    assert slots["A"][0]["role"] == "只提供镜框外形"
    context, _ = videoplan.plan_context(slots, read, {})
    assert context["shots"][0]["propStates"] == {"mirror": "倾斜"}
    assert context["promptReferences"]["A"] == ["<Picture 1> supplies the frame shape."]
    assert context["segmentPurposes"][0]["omit"] == "拿起过程"


def test_reference_packet_checksum_is_verified(tmp_path):
    packet = make_delivery(tmp_path)
    packet.write_text("{}")
    with pytest.raises(ValueError, match="采用版本发生变化"):
        videoplan.material(tmp_path, "d")


def legacy_stamp(tmp_path):
    # Pre-upgrade code didn't see the packet in episode.json.
    slots, read = videoplan.material(tmp_path, "d")
    slots["A"][0]["observation"] = {}
    return videoplan.plan_context(slots, read, {})[1]


@pytest.mark.parametrize("all_decided", [False, True])
def test_upgrade_keeps_old_input_and_decided_segments(tmp_path, monkeypatch, all_decided):
    make_delivery(tmp_path)
    stamp = legacy_stamp(tmp_path)
    finished = [independent("A")]
    if all_decided:
        finished.append(independent("B"))
    (tmp_path / "continuity-plan-partial.json").write_bytes(canonical(dict(hash=stamp, decisions=finished)))
    calls = []
    def start(req):
        calls.append(req)
        assert "无底座，薄边框" not in req.prompt
        assert "只补齐其余段" in req.prompt
        assert json.loads(req.prompt.rsplit("：", 1)[-1]) == finished
        return SimpleNamespace(ok=True, structured=dict(decisions=[independent("B")]))
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, None))
    assert videoplan.plan(tmp_path, "d", tmp_path) == []
    receipt = tmp_path / "continuity-plan.json"
    original = receipt.read_bytes()
    saved = json.loads(original)
    assert saved["hash"] == stamp and saved["decisions"] == [independent("A"), independent("B")]
    assert videoplan.plan(tmp_path, "d", tmp_path) == []
    assert receipt.read_bytes() == original
    assert len(calls) == (0 if all_decided else 1)


def test_new_plan_keeps_observations_and_only_resumes_missing_segment(tmp_path, monkeypatch):
    make_delivery(tmp_path)
    calls = []
    def start(req):
        calls.append(req)
        assert "无底座，薄边框" in req.prompt
        if len(calls) == 1:
            return SimpleNamespace(ok=True, structured=dict(decisions=[independent("A")]))
        assert "只补齐其余段" in req.prompt
        if len(calls) == 2:
            return SimpleNamespace(ok=False, error_class="network", diagnostic="模拟中断")
        return SimpleNamespace(ok=True, structured=dict(decisions=[independent("B")]))
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, None))
    with pytest.raises(videoplan.RetryablePlanError):
        videoplan.plan(tmp_path, "d", tmp_path)
    partial = json.loads((tmp_path / "continuity-plan-partial.json").read_bytes())
    assert partial["decisions"] == [independent("A")]
    assert videoplan.plan(tmp_path, "d", tmp_path) == []
    saved = json.loads((tmp_path / "continuity-plan.json").read_bytes())
    assert saved["hash"] == partial["hash"] and len(calls) == 3


def test_old_accepted_plan_recovers_by_original_id_after_restart(tmp_path, monkeypatch):
    from test_chat_api_receipts import mock_transport
    from workbench.providers import OPENAI_BASE
    make_delivery(tmp_path)
    stamp = legacy_stamp(tmp_path)
    work = tmp_path / "planning/work"
    work.mkdir(parents=True)
    marker = work / "api-dispatch-1.json"
    prior = dict(provider="api:old", binding="original", purpose="video_continuity", attempt=1,
                 model="old-model", state="submitted", api="responses", background=True,
                 runId="video-plan-" + stamp[:16], responseId="resp_accepted")
    marker.write_bytes(canonical(prior))
    with sqlite3.connect(tmp_path / "workbench.sqlite") as db:
        db.execute("CREATE TABLE api_provider(id,binding,base_url,auth)")
        db.execute("INSERT INTO api_provider VALUES (?,?,?,?)", ("old", "original", OPENAI_BASE, "local"))
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: pytest.fail("must never start a new request"))
    calls = []
    decisions = [independent("A"), independent("B")]
    def handle(req):
        calls.append((req.method, req.url.path))
        if len(calls) == 1:
            return httpx.Response(200, json=dict(id="resp_accepted", status="in_progress"))
        return httpx.Response(200, json=dict(id="resp_accepted", status="completed", output=[
            dict(type="message", role="assistant", content=[
                dict(type="output_text", text=json.dumps(dict(decisions=decisions)))])]))
    mock_transport(monkeypatch, handle)
    with pytest.raises(videoplan.RetryablePlanError):
        videoplan.plan(tmp_path, "d", tmp_path)
    assert json.loads(marker.read_bytes())["state"] == "submitted"
    with monkeypatch.context() as crash:
        def interrupted(path, data):
            assert path.name == "continuity-plan-partial.json"
            raise InterruptedError("模拟已取回结果、尚未保存分段决定时退出")
        crash.setattr(videoplan, "write_atomic", interrupted)
        with pytest.raises(InterruptedError):
            videoplan.plan(tmp_path, "d", tmp_path)
    assert videoplan.plan(tmp_path, "d", tmp_path) == []
    assert videoplan.plan(tmp_path, "d", tmp_path) == []
    saved = json.loads((tmp_path / "continuity-plan.json").read_bytes())
    assert saved["hash"] == stamp and saved["decisions"] == decisions
    assert calls == [("GET", "/v1/responses/resp_accepted")] * 2
    assert list(work.glob("api-dispatch-*.json")) == [marker]
    recovered = json.loads(marker.read_bytes())
    assert recovered["runId"] == prior["runId"] and recovered["recovered"]


def test_compatible_unknown_plan_is_not_sent_to_new_expert(tmp_path, monkeypatch):
    make_delivery(tmp_path)
    work = tmp_path / "planning/work"
    work.mkdir(parents=True)
    marker = work / "api-dispatch-1.json"
    original = canonical(dict(state="submitted", purpose="video_continuity", provider="api:original"))
    marker.write_bytes(original)
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: pytest.fail("must retain original receipt"))
    with pytest.raises(videoreview.MediaSubmissionUnknown):
        videoplan.plan(tmp_path, "d", tmp_path)
    assert marker.read_bytes() == original
    assert list(work.glob("api-dispatch-*.json")) == [marker]


@pytest.mark.parametrize("approved,sent", [(False, False), (True, False), (True, True)])
def test_queue_only_applies_expert_approved_references(tmp_path, monkeypatch, approved, sent):
    slots = {s: [dict(name="道具", protected=False)] for s in "AB"}
    monkeypatch.setattr(videoplan, "material", lambda *_: (slots, None))
    q = VideoQueue(tmp_path)
    q.enqueue_batch("d", [dict(segment=s, dependencies=[], automatic=True) for s in "AB"])
    future = q.future_refs("d", "A")
    if sent:
        with q.db() as db: db.execute("UPDATE job SET state='生成中',account='x' WHERE segment='B'")
    suggestions = [dict(target="B", slot=1, seconds=1, note="实际斜坡")]
    report = dict(usableStart=0, usableEnd=2, carryForward=suggestions)
    if approved: report["confirmedCarryForward"] = suggestions
    q.finish(dict(delivery="d", segment="A"), q.directory("d", "A", 0), report, future)
    assert bool(q.view("d")["jobs"][1]["deps"]) == (approved and not sent)


@pytest.mark.parametrize("keep", [False, True])
def test_review_preserves_independent_suggestion_but_executes_expert_list(tmp_path, monkeypatch, keep):
    folder = tmp_path / "round-0"
    folder.mkdir()
    (folder / "result.mp4").write_bytes(b"video")
    (folder / "trial.json").write_bytes(canonical(dict(status="downloaded", sha256=file_sha256(folder / "result.mp4"))))
    root = tmp_path / "delivery"
    (root / "交接来源").mkdir(parents=True)
    docs = {"剧本.json": dict(shootingSegments=[dict(id=s, action="开门") for s in "AB"]),
            "制作方案.json": dict(shots=[dict(id="S1", segment="A", action="开门")])}
    files = {}
    for name, value in docs.items():
        rel = "交接来源/" + name
        (root / rel).write_bytes(canonical(value))
        files[rel] = file_sha256(root / rel)
    (root / "manifest.json").write_bytes(canonical(dict(files=files)))
    monkeypatch.setattr(videosegment, "episode_expert", lambda *_: (None, {}, {}, root))
    suggestion = dict(target="B", slot=1, seconds=1, note="门的实际开度")
    opinion = dict(decision="采用", usableStart=0, usableEnd=2, reason="可用", carryForward=[suggestion])
    monkeypatch.setattr(videoreview, "visual_review", lambda *a, **kw: dict(visualReview=opinion))
    def verdict(data, delivery, role, purpose, out, prompt, schema, **kwargs):
        assert '"future"' in prompt and "后段门框参考" in prompt
        assert schema["properties"]["confirmedCarryForward"]["type"] == "array"
        assert "confirmedCarryForward" not in schema["required"]
        return dict(result=dict(action="采用", reason="专家裁决", confirmedCarryForward=[suggestion] if keep else []))
    monkeypatch.setattr(videoreview, "media_verdict", verdict)
    future = {"B": dict(references=[dict(name="后段门框参考", protected=False)], planned=[])}
    final = videosegment.review(tmp_path, "d", "A", folder, future=future)
    assert final["independentReview"]["carryForward"] == [suggestion]
    assert final["visualReview"]["confirmedCarryForward"] == ([suggestion] if keep else [])


@pytest.fixture
def missing_case(tmp_path, monkeypatch):
    from test_h3rework import ORIGINAL
    source = tmp_path / "source"
    (source / "expert").mkdir(parents=True)
    (source / "result.mp4").write_bytes(b"reviewed")
    (source / "expert/visual-review.json").write_bytes(canonical(dict(
        visualReview=dict(usableStart=0, usableEnd=3), evidence=dict(sha256=file_sha256(source / "result.mp4")))))
    seg = dict(prompt=ORIGINAL, refs=[dict(assetId="original")])
    monkeypatch.setattr(videosegment, "load_segment", lambda *_: (copy.deepcopy(seg), {"original": dict(kind="image", name="原参考")}, {}))
    monkeypatch.setattr(videoreview, "pick_source_time", lambda *_: None)
    return ORIGINAL, source, dict(source="A", slot=1, seconds=None, note="终态", required=True)


@pytest.mark.parametrize("required", [True, False])
def test_missing_required_frame_goes_to_expert_before_generation(tmp_path, monkeypatch, missing_case, required):
    original, source, dep = missing_case
    dep["required"] = required
    calls = []
    def resolve(*args):
        calls.append(args)
        return original + " expert-approved"
    monkeypatch.setattr(videojoin, "resolve_missing", resolve)
    prepared, bindings = videosegment.prepare(tmp_path, "d", "B", [dep], {"A": source}, tmp_path / "round-0")
    assert bool(calls) == required
    assert prepared[0]["prompt"] == original + (" expert-approved" if required else "")
    assert not bindings


def test_missing_frame_expert_failure_defers_without_generating(tmp_path, monkeypatch, missing_case):
    _, source, dep = missing_case
    slots = {s: [dict(name="道具", protected=False)] for s in "AB"}
    monkeypatch.setattr(videoplan, "material", lambda *_: (slots, None))
    q = VideoQueue(tmp_path)
    q.enqueue_batch("d", [dict(segment="B", dependencies=[dep])])
    def failed(*args): raise videoreview.MediaCallError("专家连接暂时超时")
    monkeypatch.setattr(videojoin, "resolve_missing", failed)
    monkeypatch.setattr(videosegment, "generate", lambda *a, **kw: pytest.fail("must wait for expert decision"))
    q.execute(dict(delivery="d", segment="B", round=0, changes="[]", state="生成中"), {}, [dep], {"A": source})
    with q.db() as db:
        assert db.execute("SELECT state FROM job").fetchone()[0] == "排队中"
        assert db.execute("SELECT count(*) FROM media_retry").fetchone()[0] == 1


def test_missing_resolution_local_edit_is_confirmed_and_reused(tmp_path, monkeypatch, missing_case):
    original, source, dep = missing_case
    from test_h3rework import OLD
    windows = [dict(id=f"S{n}", segment="B", order=n) for n in (1, 2)]
    docs = {"交接来源/制作方案.json": dict(shots=windows),
            "交接来源/剧本.json": dict(shootingSegments=[dict(id="B")])}
    monkeypatch.setattr(videoplan, "material", lambda *_: ({"B": [dict(name="原参考")]}, docs.__getitem__))
    monkeypatch.setattr(videosegment, "episode_expert", lambda *_: (None, {}, {}, None))
    calls = []
    decisions = iter([
        dict(action="局部调整本段", reason="切到本段已有稳定状态", shots=[1], change="改本镜起始动作"),
        dict(action="退回补修", reason="保留同镜后半动作"),
        dict(action="局部调整本段", reason="切到本段已有稳定状态", shots=[1], change="改本镜起始动作"),
        dict(action="确认提交", reason="局部接点达标"),
    ])
    def verdict(*args, **kwargs):
        calls.append(args[3])
        return dict(result=next(decisions))
    monkeypatch.setattr(videoreview, "media_verdict", verdict)
    assignments = []
    def revise(data, delivery, prompt, changes, bindings, folder, **kwargs):
        assignments.append(kwargs["assignment"])
        assert changes[0].startswith("[Shot 1]")
        return prompt.replace(OLD, "The magazine is already lowered.")
    monkeypatch.setattr(h3rework, "compile_revision", revise)
    args = (tmp_path, "d", "B", tmp_path / "round-0", original, [dep], {"A": source})
    with pytest.raises(h3rework.WriterRevisionError): videojoin.resolve_missing(*args)
    result = videojoin.resolve_missing(*args)
    assert assignments[1]["feedback"]["reason"] == "保留同镜后半动作"
    assert result != original
    monkeypatch.setattr(videoreview, "media_verdict", lambda *a, **kw: pytest.fail("confirmed prompt should be reused"))
    assert videojoin.resolve_missing(*args) == result
