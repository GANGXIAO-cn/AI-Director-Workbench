import json

import httpx

from workbench.apiimages import OpenAIImageAPIProvider
from workbench.db import connect, new_id, transaction
from workbench.images import ImageOutcome, image_wait_timeout, png_bytes
from test_continuous_wake import recoverable_direct_batch


def _seed_timing(db, episode_id, provider, operation, durations, base_ts=1000.0):
    for idx, dur in enumerate(durations):
        bid = new_id()
        rid = new_id()
        t0 = base_ts + idx * 10
        db.execute(
            "INSERT INTO image_batch(id,episode_id,input_hash,provider,model,operation,size,count,spec,cost_state,summary_hash,authorization,state,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bid, episode_id, f"h-{idx}-{bid[:6]}", provider, "m", operation, "64x64", 1, "{}", "unknown", f"s-{idx}", "{}", "completed", t0),
        )
        db.execute(
            "INSERT INTO image_request(id,batch_id,ordinal,local_request_id,state,submitted_at,ended_at) VALUES(?,?,?,?,?,?,?)",
            (rid, bid, 1, f"req-{bid[:8]}-01", "succeeded", t0, t0 + dur),
        )


def test_image_wait_timeout_uses_3x_median_with_clamp_and_fallback(tmp_path):
    env, eid, cid, bid = recoverable_direct_batch(tmp_path)
    wb = env.wb
    with connect(wb.db_path) as db:
        assert image_wait_timeout(db, "openai-image-api", "generate") == 300

    # Fast channel: median 20s -> 3x = 60s, clamped to min 120s
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "openai-image-api", "edit", [15, 20, 20, 25, 30])
        assert image_wait_timeout(db, "openai-image-api", "edit") == 120

    # Typical channel: median 100s -> 3x = 300s
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "openai-image-api", "generate", [80, 95, 100, 110, 200])
        assert image_wait_timeout(db, "openai-image-api", "generate") == 300

    # Slow channel: median 260s -> 3x = 780s, clamped to max 600s
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "slow-provider", "generate", [240, 250, 260, 280, 300])
        assert image_wait_timeout(db, "slow-provider", "generate") == 600

    # Another operation with <5 samples falls back to same provider's samples
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "slow-provider", "edit", [10, 12])
        assert image_wait_timeout(db, "slow-provider", "edit") == 600


def test_mark_stalled_enables_cannot_retrieve_only_when_safe(tmp_path):
    p = OpenAIImageAPIProvider(tmp_path / "image-api", transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    job = p.root / "req-stalled"
    job.mkdir(parents=True)
    (job / "receipt.json").write_text(json.dumps({"state": "unknown"}))
    assert not p.cannot_retrieve("req-stalled")

    assert p.mark_stalled("req-stalled", "stalled timeout")
    assert p.cannot_retrieve("req-stalled")

    # Background receipt must not be marked retrievable-as-stalled
    job_bg = p.root / "req-bg"
    job_bg.mkdir(parents=True)
    (job_bg / "receipt.json").write_text(json.dumps({"state": "unknown", "background": True}))
    assert not p.mark_stalled("req-bg", "stalled timeout")
    assert not p.cannot_retrieve("req-bg")

    # Existing result.png must not be overwritten
    job_done = p.root / "req-done"
    job_done.mkdir(parents=True)
    (job_done / "receipt.json").write_text(json.dumps({"state": "unknown"}))
    (job_done / "result.png").write_bytes(png_bytes(64, 64))
    assert not p.mark_stalled("req-done", "stalled timeout")
    assert not p.cannot_retrieve("req-done")


def test_stalled_submitted_request_expires_to_unknown_then_auto_replaces(tmp_path):
    env, eid, cid, bid = recoverable_direct_batch(tmp_path)
    wb = env.wb
    now = wb.clock()
    # Seed 5 fast samples (median 60s -> 3x = 180s) for fake-image generate
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "fake-image", "generate", [50, 55, 60, 65, 70])
        db.execute("UPDATE image_request SET state='submitted', submitted_at=?, ended_at=NULL, error=NULL WHERE batch_id=?", (now, bid))
        db.execute("UPDATE image_batch SET state='authorized' WHERE id=?", (bid,))

    stalled_marked = []
    env.images.mark_stalled = lambda rid, err: stalled_marked.append((rid, err)) or True

    # Before 180s limit: untouched
    assert wb._expire_stalled_image_requests([wb._continuous_record(cid)], now + 179) == set()
    assert wb.batch_view(bid)["requests"][0]["state"] == "submitted"

    # At/after 180s limit: expires to 'unknown' (never 'confirmed_not_executed')
    assert wb._expire_stalled_image_requests([wb._continuous_record(cid)], now + 180) == {bid}
    req0 = wb.batch_view(bid)["requests"][0]
    assert req0["state"] == "unknown"
    assert req0["ended_at"] == now + 180
    assert "180" in req0["error"]
    assert len(stalled_marked) == 1

    # After 30s grace period: automatic replacement is created and run wakes up
    assert wb.changed_continuous_runs(now + 180 + 31) == [cid]
    reqs = wb.batch_view(bid)["requests"]
    assert len(reqs) == 2
    assert reqs[0]["state"] == "unknown"
    assert reqs[1]["state"] == "pending" and reqs[1]["replaces_id"] == reqs[0]["id"]


def test_stalled_submitted_request_recovers_local_result_if_already_saved(tmp_path):
    env, eid, cid, bid = recoverable_direct_batch(tmp_path)
    wb = env.wb
    now = wb.clock()
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "fake-image", "generate", [50, 55, 60, 65, 70])
        db.execute("UPDATE image_request SET state='submitted', submitted_at=?, ended_at=NULL, error=NULL WHERE batch_id=?", (now, bid))
        db.execute("UPDATE image_batch SET state='authorized' WHERE id=?", (bid,))

    width, height = map(int, wb.batch_view(bid)["size"].split("x"))
    env.images.inspect = lambda _: ImageOutcome("succeeded", png_bytes(width, height))

    assert wb._expire_stalled_image_requests([wb._continuous_record(cid)], now + 200) == set()
    assert wb.batch_view(bid)["state"] == "completed"
    assert len(wb.batch_view(bid)["requests"]) == 1


def test_paused_continuous_run_does_not_expire_stalled_image(tmp_path):
    env, eid, cid, bid = recoverable_direct_batch(tmp_path)
    wb = env.wb
    now = wb.clock()
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "fake-image", "generate", [50, 55, 60, 65, 70])
        db.execute("UPDATE image_request SET state='submitted', submitted_at=?, ended_at=NULL, error=NULL WHERE batch_id=?", (now, bid))
        db.execute("UPDATE image_batch SET state='authorized' WHERE id=?", (bid,))

    snapshot = wb._continuous_record(cid)
    wb.pause_continuous(cid)
    assert wb._expire_stalled_image_requests([snapshot], now + 1000) == set()
    assert wb.batch_view(bid)["requests"][0]["state"] == "submitted"
