"""Combine retained drafts, a real package, conflicting expert decisions and a queue restart."""
import json
from types import SimpleNamespace

from test_continuous_wake import run_record
from test_publish_correction import interrupted, saved, setup_copy, upstream
from test_video_continuity import independent
from workbench import filmauto, publishing, videoplan
from workbench.executors.base import ExecOutcome
from workbench.storage import file_sha256
from workbench.videoqueue import VideoQueue


def test_resume_missing_cues_then_pause_after_continuity_before_enqueue(tmp_path, monkeypatch):
    env, eid, writer, full = setup_copy(tmp_path, 3)
    wb = env.wb
    before = upstream(env, eid)
    first = dict(full, cues=full["cues"][::2])
    patch = dict(cues=[full["cues"][1]], platforms={"tiktok": {"title": "Unrequested"}})
    rid = interrupted(env, eid, first, patch, "回包两次不符合契约")
    original_calls = len(writer.calls)
    pid = wb.run_manifest(rid)["manifest"]["projectId"]
    expected = publishing.normalize_four_platform_copy(full["platforms"], cfg=wb.publish_settings(pid))
    wb.set_publish_settings(pid, dict(title_prefix="NEW "))
    command = wb.retry_run(rid, command_id="recover")
    env.drain(command["runId"])
    assert wb.retry_run(rid, command_id="recover") == command
    assert len(writer.calls) == original_calls
    vid, recovered = saved(env, rid)
    assert recovered["cues"] == full["cues"] and recovered["platforms"] == expected
    assert recovered["platforms"]["tiktok"]["title"] == "A noise!"
    art = env.art(eid, "publish")
    assert len(art["versions"]) == 1 and not art["adopted_version_id"]
    wb.adopt(art["id"], vid, None, "adopt-once")
    cid = run_record(env, eid, stage="delivery")
    assert wb._continuous_delivery(cid)
    current = wb._continuous_record(cid)
    assert current["state"] == "done" and "待开工" in current["reason"]
    did = current["cursor"]["deliveryId"]
    assert wb.verify_delivery(did)["ok"]
    folder = wb.store.root / wb.delivery_view(did)["relpath"]
    package = folder / "episode.json"
    stamp = file_sha256(package)
    data = json.loads(package.read_bytes())["workbench"]
    assert data["finecut"]["cues"] == full["cues"]
    assert data["adopted"]["publish"] == vid
    assert wb.compose_publish(eid, vid)["settings"]["title_prefix"] == "Old "
    queued, decisions = [], []
    queue = VideoQueue(wb.store.root)
    enqueue = VideoQueue.enqueue_batch
    def track(self, delivery, items, **kw):
        queued.append((delivery, [i["segment"] for i in items], kw["whole_episode"]))
        return enqueue(self, delivery, items, **kw)
    def solve(req):
        decisions.append(req)
        if len(decisions) == 1:
            one, two, three = map(independent, ("G01", "G02", "G03"))
            rows = [one, two, three, dict(two, reason="另一份判断")]
        else:
            assert len(decisions) == 2 and "只补齐其余段" in req.prompt
            queue.pause(did, True)
            rows = [dict(independent("G02"), reason="已复核这一段")]
        return ExecOutcome(True, structured=dict(decisions=rows))
    monkeypatch.setattr(VideoQueue, "enqueue_batch", track)
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=solve), {}, {}, folder))
    # A valid final decision can land during a director pause. It is reusable, not a licence to start.
    filmauto.advance(wb, queue)
    assert len(decisions) == 2 and queued == []
    queue = VideoQueue(wb.store.root)
    filmauto.recover_existing(wb)
    filmauto.advance(wb, queue)
    with queue.db() as db:
        assert not db.execute("SELECT 1 FROM job").fetchone()
        assert not db.execute("SELECT 1 FROM soundtrack").fetchone()
    assert len(decisions) == 2 and queued == []
    queue.pause(did, False)
    for _ in range(2):
        filmauto.advance(wb, queue)
        assert filmauto.resume_delivery(wb, did)["state"] == "已开工"
    assert len(decisions) == 2 and queued == [(did, ["G01", "G02", "G03"], True)]
    with queue.db() as db:
        assert [tuple(r) for r in db.execute("SELECT segment,state FROM job ORDER BY segment")] == [
            (sid, "排队中") for sid in ("G01", "G02", "G03")]
        brief, = db.execute("SELECT brief FROM soundtrack").fetchall()
        score = json.loads(brief[0])
        assert score["publish"] == vid and score["musicState"] == "enabled"
    assert file_sha256(package) == stamp and upstream(env, eid) == before
    assert len(env.art(eid, "publish")["versions"]) == 1
    assert not queue.running
