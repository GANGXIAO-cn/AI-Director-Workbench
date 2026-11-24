"""A new binding intent must not reuse an older command's receipt."""
import pytest

from test_continuous_finishing import finishing_fixture
from workbench.continuous_judgments import fingerprint


@pytest.mark.parametrize("change", ["plan", "shots", "reason", "need_key"])
def test_binding_command_identifies_complete_intent(tmp_path, monkeypatch, change):
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb, eid = env.wb, case["eid"]
    vid = case["img"]["versionId"]
    plan_id = env.art(eid, "plan")["adopted_version_id"]
    expected = wb._continuous_image_rule(eid, vid)
    calls = []
    monkeypatch.setattr(wb, "bind_required_image", lambda *args, **kw: calls.append((args, kw)))
    monkeypatch.setattr(wb, "_continuous_log", lambda *args, **kw: None)
    args = [cid, vid, ["S01"], plan_id, "worksheet", "same-materials", "按分镜选用", expected]
    wb._continuous_bind(*args)
    if change == "plan":
        args[3] = wb.save_manual(env.art(eid, "plan")["id"], plan_id,
            dict(notes="仅修改备注"), "binding-next-plan")["versionId"]
    elif change == "shots":
        args[2] = ["S02"]
    elif change == "reason":
        args[6] = "修正后的用途说明"
    need_key = "prop-one" if change == "need_key" else None
    wb._continuous_bind(*args, need_key=need_key)
    wb._continuous_bind(*args, need_key=need_key)
    assert calls[0][1]["command_id"] != calls[1][1]["command_id"]
    assert calls[1][1]["command_id"] == calls[2][1]["command_id"]


def test_saved_old_command_does_not_block_new_plan_and_replay_is_idempotent(tmp_path):
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb, eid = env.wb, case["eid"]
    vid = case["img"]["versionId"]
    plan_id = env.art(eid, "plan")["adopted_version_id"]
    original = wb._continuous_image_rule(eid, vid)
    basis = "same-materials"
    legacy = f"{cid}:bind:{vid}:worksheet:{basis}:{fingerprint(original)}"
    wb.bind_required_image(eid, vid, ["S01"], plan_id, "worksheet", basis,
                           "按分镜选用", original, command_id=legacy)
    expected = wb._continuous_image_rule(eid, vid)
    # The same pre-state can recur after another binding, as in E27. An old
    # successful command must not claim the next version's different intent.
    collision = f"{cid}:bind:{vid}:worksheet:{basis}:{fingerprint(expected)}"
    with env.db() as db:
        wb._command(db, collision, "bind_required_image",
            [eid, vid, ["S01"], plan_id, "worksheet", basis, "按分镜选用", expected, None],
            lambda: dict(ok=True))
    next_plan, _ = env.save_adopt(eid, "plan", dict(case["plan"], notes="新稿备注"), "binding-revised-plan")
    calls_before = len(env.codex.calls)
    wb._continuous_bind(cid, vid, ["S02"], next_plan, "worksheet", basis, "按分镜选用", expected)
    saved = wb._continuous_image_rule(eid, vid)
    with env.db() as db:
        count = db.execute("SELECT count(*) FROM command WHERE kind='bind_required_image'").fetchone()[0]
    wb._continuous_bind(cid, vid, ["S02"], next_plan, "worksheet", basis, "按分镜选用", expected)
    assert wb._continuous_image_rule(eid, vid) == saved
    assert saved["autoBindings"]["worksheet"]["shotIds"] == ["S02"]
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM command WHERE kind='bind_required_image'").fetchone()[0] == count
    assert len(env.codex.calls) == calls_before
