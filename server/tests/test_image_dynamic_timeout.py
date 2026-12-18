import json
from contextlib import contextmanager

import httpx
import pytest

from workbench.apiimages import OpenAIImageAPIProvider
from workbench.db import connect, new_id, transaction
from workbench.images import ImageOutcome, image_wait_timeout, png_bytes
from test_continuous_wake import recoverable_direct_batch


def test_late_image_between_queue_and_send_is_used_once(tmp_path):
    env, eid, cid, bid = recoverable_direct_batch(tmp_path)
    wb = env.wb
    original, = wb.batch_view(bid)["requests"]
    assert wb.changed_continuous_runs(original["ended_at"] + 31) == [cid]
    assert wb.batch_view(bid)["requests"][-1]["state"] == "pending"
    data = png_bytes(*map(int, wb.batch_view(bid)["size"].split("x")))
    env.images.inspect = lambda rid: ImageOutcome("succeeded", data, "late") if rid == original["local_request_id"] else None
    env.images.cannot_retrieve = lambda _: False
    wb.execute_batch(bid)
    assert env.images.sent == 1
    batch = wb.batch_view(bid)
    first, second = batch["requests"]
    assert batch["state"] == "completed" and first["state"] == "succeeded" and not first["replaced"]
    assert first["provider_request_id"] == "late" and first["asset_version_id"]
    assert second["state"] == "cancelled" and second["submitted_at"] is None
    assert second["replaces_id"] == first["id"] and not second["asset_version_id"]
    assert wb._need(eid, "bell")["candidates"] == [first["asset_version_id"]]
    wb.settle_unknown_requests([bid])
    assert wb.batch_view(bid)["requests"] == batch["requests"] and env.images.sent == 1


def test_pending_replacement_waits_if_confirmation_lost(tmp_path):
    env, eid, cid, bid = recoverable_direct_batch(tmp_path)
    wb = env.wb
    original, = wb.batch_view(bid)["requests"]
    assert wb.changed_continuous_runs(original["ended_at"] + 31) == [cid]
    env.images.cannot_retrieve = lambda _: False
    wb.execute_batch(bid)
    assert env.images.sent == 1
    assert wb.batch_view(bid)["requests"][-1]["submitted_at"] is None
    assert wb._retry_unretrievable_images([wb._continuous_record(cid)], wb.clock()+600) == (set(), set())
    env.images.inspect = lambda _: ImageOutcome("succeeded", png_bytes(*map(int, wb.batch_view(bid)["size"].split("x"))))
    wb.settle_unknown_requests([bid])
    assert wb.batch_view(bid)["state"] == "completed" and env.images.sent == 1


@pytest.mark.parametrize("late", [True, False])
def test_direct_slot_checks_original_channel_after_switch(tmp_path, monkeypatch, late):
    env, eid, cid, bid = recoverable_direct_batch(tmp_path)
    wb = env.wb
    batch = wb.batch_view(bid)
    original, = batch["requests"]
    assert wb.changed_continuous_runs(original["ended_at"] + 31) == [cid]
    data = png_bytes(*map(int, batch["size"].split("x")))
    calls = []
    direct = OpenAIImageAPIProvider(tmp_path / "direct", transport=httpx.MockTransport(lambda _: pytest.fail("unexpected network")))
    wb.image_providers_map[direct.name] = direct
    monkeypatch.setattr(wb, "_current_image_route", lambda b, item: dict(
        provider=direct.name, model="test", size=b["size"], quality="low"))
    slot = direct.slot
    @contextmanager
    def acquire():
        with slot():
            if late:
                env.images.inspect = lambda rid: ImageOutcome("succeeded", data, "late-original")
                env.images.cannot_retrieve = lambda _: False
            yield
    def send(req):
        calls.append(req["local_request_id"])
        return ImageOutcome("succeeded", data, "new-image")
    monkeypatch.setattr(direct, "slot", acquire)
    monkeypatch.setattr(direct, "_submit", send)
    final = wb.execute_batch(bid)
    first, retry = final["requests"]
    assert final["state"] == "completed" and env.images.sent == 1
    assert calls == ([] if late else [retry["local_request_id"]])
    assert (first if late else retry)["provider_request_id"] == ("late-original" if late else "new-image")
    assert (retry["submitted_at"] is None) == late
    assert len(wb._need(eid, "bell")["candidates"]) == 1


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

    # Fast channel: median 20s -> 3x = 60s, clamped to min 300s
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "openai-image-api", "edit", [15, 20, 20, 25, 30])
        assert image_wait_timeout(db, "openai-image-api", "edit") == 300

    # Typical channel: median 100s -> 3x = 300s
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "openai-image-api", "generate", [80, 95, 100, 110, 200])
        assert image_wait_timeout(db, "openai-image-api", "generate") == 300

    # 780s now falls inside the range. Check the 900s cap separately.
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "slow-provider", "generate", [240, 250, 260, 280, 300])
        assert image_wait_timeout(db, "slow-provider", "generate") == 780
        _seed_timing(db, eid, "slower", "generate", [300, 310, 320, 330, 340])
        assert image_wait_timeout(db, "slower", "generate") == 900

    # Another operation with <5 samples falls back to same provider's samples
    with transaction(wb.db_path) as db:
        _seed_timing(db, eid, "slow-provider", "edit", [10, 12])
        # All seven samples together have a median of 250s.
        assert image_wait_timeout(db, "slow-provider", "edit") == 750


def test_mark_stalled_is_not_evidence_of_remote_completion(tmp_path):
    p = OpenAIImageAPIProvider(tmp_path / "image-api", transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    job = p.root / "req-stalled"
    job.mkdir(parents=True)
    (job / "receipt.json").write_text(json.dumps({"state": "unknown"}))
    assert not p.cannot_retrieve("req-stalled")

    assert p.mark_stalled("req-stalled", "stalled timeout")
    assert not p.cannot_retrieve("req-stalled")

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


def test_stalled_submitted_request_needs_explicit_confirmation_before_retry(tmp_path):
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

    # Even E71's slowest original (284s) is inside the new minimum.
    env.images.cannot_retrieve = lambda _: False
    assert wb._expire_stalled_image_requests([wb._continuous_record(cid)], now + 299) == set()
    assert wb.batch_view(bid)["requests"][0]["state"] == "submitted"

    assert wb._expire_stalled_image_requests([wb._continuous_record(cid)], now + 300) == {bid}
    req0 = wb.batch_view(bid)["requests"][0]
    assert req0["state"] == "unknown"
    assert req0["ended_at"] == now + 300
    assert "300" in req0["error"]
    assert stalled_marked == []

    assert wb.changed_continuous_runs(now + 331) == []
    assert len(wb.batch_view(bid)["requests"]) == 1 and env.images.sent == 1
    env.images.cannot_retrieve = lambda _: True
    assert wb.changed_continuous_runs(now + 365) == [cid]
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

    assert wb._expire_stalled_image_requests([wb._continuous_record(cid)], now + 301) == set()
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
