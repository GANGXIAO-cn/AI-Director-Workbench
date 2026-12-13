"""Exercise the production start button and scheduler without remote services."""
import json
from types import SimpleNamespace

import pytest

from helpers import Env
from test_continuous_wake import run_record
from workbench import filmauto, videoapi, videoplan
from workbench.executors.base import ExecOutcome
from workbench.videoqueue import VideoQueue


@pytest.fixture
def start(tmp_path, monkeypatch):
    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [8000], "G02": [8000]})
    eid, did = case["eid"], case["delivery"]["deliveryId"]
    q = VideoQueue(env.wb.store.root)
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(filmauto, "time", SimpleNamespace(time=lambda: clock.now))
    calls, batches = [], []
    enqueue = q.enqueue_batch

    def record(delivery, items, **options):
        batches.append((delivery, [i["segment"] for i in items]))
        return enqueue(delivery, items, **options)

    def plan(req):
        calls.append(req.attempt)
        if len(calls) == 1:
            return ExecOutcome(False, error_class="timeout", diagnostic="request timed out")
        return ExecOutcome(True, structured={"decisions": [
            dict(target=s, decision="独立生成", reason="已有参考足够", dependencies=[])
            for s in ("G01", "G02")]})

    monkeypatch.setattr(q, "enqueue_batch", record)
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=plan), {}, {}, None))
    route = next(r for r in videoapi.router(q, False, env.wb).routes if r.path.endswith("/start/retry"))

    def state():
        with env.db() as db:
            return tuple(db.execute("SELECT f.state,r.attempts,r.retry_at FROM film_start f "
                                    "LEFT JOIN film_start_recovery r USING(episode_id,publish) "
                                    "WHERE f.episode_id=?", (eid,)).fetchone())

    def finished():
        assert state()[0] == "已开工" and len(calls) == 2
        assert batches == [(did, ["G01", "G02"])]
        with q.db() as db:
            assert db.execute("SELECT count(*) FROM job WHERE delivery=?", (did,)).fetchone()[0] == 2
            assert db.execute("SELECT count(*) FROM soundtrack WHERE delivery=?", (did,)).fetchone()[0] == 1
        with env.db() as db:
            assert db.execute("SELECT count(*) FROM delivery WHERE episode_id=?", (eid,)).fetchone()[0] == 1

    return SimpleNamespace(env=env, eid=eid, did=did, q=q, clock=clock, calls=calls, batches=batches,
                           tick=lambda: filmauto.advance(env.wb, q), state=state, finished=finished,
                           click=lambda: route.endpoint(did))


def test_same_delivery_button_retries_blocked_start_only_once(start):
    s = start
    s.tick()
    assert s.state() == ("开工受阻", 1, None)
    # Existing blocked handoff from a version with no scheduled retry.
    run_record(s.env, s.eid, state="done", deliveryId=s.did)
    s.clock.now += 600
    filmauto.resume_delivery(s.env.wb, s.did)
    s.tick()
    assert len(s.calls) == 1 and not s.batches
    for _ in range(2):
        assert s.click()["start"] == {"state": "待开工", "error": ""}
    assert len(s.calls) == 1
    s.tick()
    s.click()
    s.tick()
    s.finished()


def test_advanced_delegated_timeout_waits_for_deadline_and_respects_pause(start):
    s = start
    run_record(s.env, s.eid, state="done", deliveryId=s.did)
    s.tick()
    assert s.state() == ("等待自动重试", 1, 1015)
    s.clock.now = 1014
    s.tick()
    s.q.pause(s.did, True)
    s.clock.now = 1015
    s.tick()
    assert len(s.calls) == 1 and not s.batches
    s.q.pause(s.did, False)
    s.tick()
    s.tick()
    s.finished()


def test_other_delivery_does_not_delegate_current_start(start):
    s = start
    run_record(s.env, s.eid, state="done", deliveryId="older")
    s.tick()
    s.clock.now += 600
    s.tick()
    assert s.state() == ("开工受阻", 1, None)
    assert len(s.calls) == 1 and not s.batches


def test_unknown_compatible_call_keeps_original_until_explicit_retry(start):
    s = start
    run_record(s.env, s.eid, state="done", deliveryId=s.did)
    folder = s.q.root / s.did / "planning" / "work"
    folder.mkdir(parents=True, exist_ok=True)
    prior = folder / "api-dispatch-1.json"
    original = json.dumps(dict(state="submitted", provider="api:test", totalMs=1,
                               clientRequestId="original", transportError="connection lost"))
    prior.write_text(original)
    s.tick()
    assert s.state() == ("开工受阻", 1, None)
    assert not s.calls and not s.batches
    assert s.click()["start"]["state"] == "待开工"
    s.click()
    assert prior.read_text() == original
    pointer = json.loads((folder / "video_continuity-request.json").read_bytes())
    assert pointer["attempt"] == 2 and pointer["previous"]["clientRequestId"] == "original"
    assert len(list(folder.glob("*-resubmission-*.json"))) == 1


def _status(s):
    routes = videoapi.router(s.q, False, s.env.wb).routes
    return next(r for r in routes if r.path == "/api/video/{delivery}").endpoint(s.did)


def test_analysis_timeout_progress_and_retry_count(start, monkeypatch):
    s = start
    run_record(s.env, s.eid, state="done", deliveryId=s.did)
    original = videoplan.episode_expert
    observed = []

    def inspect(req):
        observed.append((req.timeout, _status(s).get("planning")))
        return original()[0].start(req)

    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=inspect), {}, {}, None))
    s.tick()
    waiting = _status(s)
    s.q.pause(s.did, True)
    s.clock.now = 1015
    s.tick()
    paused = _status(s)
    assert paused["paused"] and len(observed) == 1 and not s.batches
    s.q.pause(s.did, False)
    s.tick()
    s.tick()
    s.finished()
    assert [limit for limit, _ in observed] == [900, 900]
    for count, (_, status) in enumerate(observed):
        assert status["startedAt"] > 0 and status["timeout"] == 900
        assert status["confirmed"] == 0 and status["total"] == 2
        assert status["retries"] == count and not status.get("retryAt")
    assert waiting["planning"]["retries"] == 0 and waiting["planning"]["retryAt"] == 1015
    assert "startedAt" not in paused["planning"]
    assert not _status(s).get("planning")


def test_analysis_partial_repair_and_manual_resume_progress(start, monkeypatch):
    s = start
    seen = []

    def analyze(req):
        seen.append((req.timeout, _status(s).get("planning"), req.prompt))
        if len(seen) == 2:
            return ExecOutcome(False, error_class="timeout", diagnostic="timeout")
        target = "G01" if len(seen) == 1 else "G02"
        return ExecOutcome(True, structured={"decisions": [
            dict(target=target, decision="独立生成", reason="参考足够", dependencies=[])]})

    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=analyze), {}, {}, None))
    s.tick()
    blocked = _status(s)
    assert blocked["start"]["state"] == "开工受阻" and not s.batches
    s.click()
    s.tick()
    s.tick()
    assert s.batches == [(s.did, ["G01", "G02"])]
    assert [p and (p["confirmed"], p["total"], p["retries"]) for _, p, _ in seen] == [
        (0, 2, 0), (1, 2, 0), (1, 2, 1)]
    assert all(limit == 900 for limit, _, _ in seen)
    assert "只补齐其余段" in seen[-1][2]
    assert blocked["planning"]["confirmed"] == 1 and blocked["planning"]["retries"] == 0
    assert "startedAt" not in blocked["planning"] and not blocked["planning"].get("retryAt")
    assert not _status(s).get("planning")


def test_analysis_running_pause_reuses_plan_without_another_request(start, monkeypatch):
    s = start
    run_record(s.env, s.eid, state="done", deliveryId=s.did)
    original = videoplan.episode_expert

    def analyze(req):
        if s.calls:
            s.q.pause(s.did, True)
        return original()[0].start(req)

    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=analyze), {}, {}, None))
    s.tick()
    s.clock.now = 1015
    s.tick()
    s.tick()
    paused = _status(s)
    assert paused["paused"] and not s.batches
    assert paused["planning"]["complete"] and paused["planning"]["retries"] == 1
    assert "startedAt" not in paused["planning"]
    assert len(s.calls) == 2
    with s.q.db() as db:
        assert not db.execute("SELECT 1 FROM job WHERE delivery=?", (s.did,)).fetchone()
        assert not db.execute("SELECT 1 FROM soundtrack WHERE delivery=?", (s.did,)).fetchone()
    receipt = s.q.root / s.did / "continuity-plan.json"
    saved = receipt.read_bytes()
    s.q.pause(s.did, False)
    s.tick()
    s.tick()
    s.finished()
    assert receipt.read_bytes() == saved


def test_manual_plan_reports_live_progress_without_changing_start_or_queue(start, monkeypatch):
    s = start
    before = s.state()
    observed = []

    def analyze(req):
        observed.append((req.timeout, _status(s)["planning"]))
        return ExecOutcome(True, structured={"decisions": [
            dict(target=t, decision="独立生成", reason="参考足够", dependencies=[])
            for t in ("G01", "G02")]})

    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=analyze), {}, {}, None))
    route = next(r for r in videoapi.router(s.q, False, s.env.wb).routes if r.path.endswith("/plan"))
    assert route.endpoint(s.did) == route.endpoint(s.did) == []
    assert len(observed) == 1 and observed[0][0] == 900
    assert observed[0][1]["total"] == 2 and observed[0][1]["retries"] == 0
    assert not _status(s).get("planning") and before == s.state() and not s.batches
