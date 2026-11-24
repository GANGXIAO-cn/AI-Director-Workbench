import json
from types import SimpleNamespace

import pytest

from workbench import mediarequests, videoreview, videosegment
from workbench.executors.base import ExecOutcome
from workbench.storage import canonical, sha256_bytes
from test_videoqueue import setup, body


def unknown_receipt(folder, number=1, **extra):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"api-dispatch-{number}.json"
    path.write_bytes(canonical(dict(provider="api:test", state="submitted", transportError="RemoteProtocolError",
                                    totalMs=12000, clientRequestId=f"request-{number}", **extra)))
    return path


@pytest.fixture
def expert(monkeypatch):
    calls = []

    def start(req):
        calls.append(req)
        if req.attempt == 1:
            unknown_receipt(req.workdir)
            return ExecOutcome(False, error_class="submission_unknown", diagnostic="unknown")
        return ExecOutcome(True, structured=dict(action="adopt", reason="可用"))

    monkeypatch.setattr(videosegment, "episode_expert", lambda *a:
                        (SimpleNamespace(start=start), dict(model="test"), {}, None))
    return calls


def verdict(folder):
    return videoreview.media_verdict(folder, "d", "expert", "video_decision", folder, "same prompt",
                                    videoreview.decision_schema(["adopt"]))


def test_unknown_is_not_a_transient_retry_and_explicit_recovery_preserves_original(tmp_path, expert):
    with pytest.raises(videoreview.MediaSubmissionUnknown):
        verdict(tmp_path)
    original = (tmp_path / "api-dispatch-1.json").read_bytes()
    authorization = mediarequests.authorize_expert_retry(tmp_path)
    assert authorization["attempt"] == 2 and authorization["previous"]["clientRequestId"] == "request-1"
    with pytest.raises(ValueError, match="没有"):
        mediarequests.authorize_expert_retry(tmp_path)
    assert verdict(tmp_path)["result"]["action"] == "adopt"
    assert verdict(tmp_path)["result"]["action"] == "adopt"
    assert [r.attempt for r in expert] == [1, 2]
    assert expert[0].prompt == expert[1].prompt
    assert (tmp_path / "api-dispatch-1.json").read_bytes() == original


@pytest.mark.parametrize("extra", [dict(background=True), dict(api="responses")])
def test_background_request_is_never_replaced(tmp_path, extra):
    unknown_receipt(tmp_path, **extra)
    with pytest.raises(ValueError, match="没有"):
        mediarequests.authorize_expert_retry(tmp_path)


def test_inflight_or_concurrent_request_cannot_be_replaced(tmp_path):
    (tmp_path / "api-dispatch-1.json").write_text(json.dumps(dict(state="submitted", provider="api:test")))
    with pytest.raises(ValueError, match="没有"):
        mediarequests.authorize_expert_retry(tmp_path)
    unknown_receipt(tmp_path)
    with mediarequests.request_lock(tmp_path, "video_decision"):
        with pytest.raises(ValueError, match="处理中"):
            mediarequests.authorize_expert_retry(tmp_path)


def test_queue_only_recovers_expert_and_keeps_video_review_and_other_segments(setup, monkeypatch, expert):
    q = setup
    q.enqueue_batch("d", [body("A"), body("B")])
    folder = q.directory("d", "A", 0)
    (folder / "expert").mkdir(parents=True)
    video = b"already generated video"
    (folder / "result.mp4").write_bytes(video)
    (folder / "trial.json").write_bytes(canonical(dict(status="downloaded", task="h3-original", sha256=sha256_bytes(video))))
    (folder / "expert/independent-review.json").write_text("existing independent opinion")
    preserved = {p: p.read_bytes() for p in (folder / "result.mp4", folder / "trial.json", folder / "expert/independent-review.json")}
    with q.db() as db:
        db.execute("UPDATE job SET state='审片中' WHERE segment='A'")
        db.execute("UPDATE job SET state='已采用' WHERE segment='B'")
        job = dict(db.execute("SELECT * FROM job WHERE segment='A'").fetchone())
    monkeypatch.setattr(videosegment, "prepare", lambda *a: (({}, {}, {}), []))
    monkeypatch.setattr(videosegment, "generate", lambda *a, **kw: pytest.fail("must not regenerate video"))

    def review(*a):
        verdict(folder / "expert")
        return dict(visualReview=dict(decision="采用"))

    monkeypatch.setattr(videosegment, "review", review)
    q.execute(job, None, [], {})
    with q.db() as db:
        assert db.execute("SELECT state FROM job WHERE segment='A'").fetchone()[0] == "需处理"
        assert db.execute("SELECT count(*) FROM media_retry").fetchone()[0] == 0
    assert q.view("d")["jobs"][0]["canRetryExpert"]
    q.dispatch()
    assert len(expert) == 1  # It no longer spins every time the queue wakes up.
    with pytest.raises(ValueError, match="重试专家确认"):
        q.retry("d", "A")
    q.retry("d", "A", resubmit_expert=True)
    with pytest.raises(ValueError):
        q.retry("d", "A", resubmit_expert=True)
    q.execute(job, None, [], {})
    with q.db() as db:
        assert [r[0] for r in db.execute("SELECT state FROM job ORDER BY segment")] == ["已采用", "已采用"]
    assert all(p.read_bytes() == raw for p, raw in preserved.items())
    assert [r.attempt for r in expert] == [1, 2]


def test_failed_replacement_requires_new_authorization(tmp_path, monkeypatch):
    unknown_receipt(tmp_path)
    mediarequests.authorize_expert_retry(tmp_path)
    calls = []
    def start(req):
        calls.append(req.attempt)
        unknown_receipt(req.workdir, req.attempt)
        return ExecOutcome(False, error_class="submission_unknown")
    monkeypatch.setattr(videosegment, "episode_expert", lambda *a:
                        (SimpleNamespace(start=start), {}, {}, None))
    with pytest.raises(videoreview.MediaSubmissionUnknown):
        verdict(tmp_path)
    assert calls == [2] and mediarequests.attempt(tmp_path, "video_decision") == 2
    assert (tmp_path / "api-dispatch-1.json").is_file()
    assert (tmp_path / "api-dispatch-2.json").is_file()
