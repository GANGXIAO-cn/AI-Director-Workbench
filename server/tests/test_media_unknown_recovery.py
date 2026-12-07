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


@pytest.mark.parametrize("carry", [False, True])
def test_codex_video_decision_requires_all_declared_fields_on_wire(tmp_path, monkeypatch, carry):
    from jsonschema import validate
    schema = videoreview.decision_schema(["采用"])
    schema["properties"].update(affectedShots={"type":"array","items":{"type":"integer"}},
                                usableEnd={"type":["number","null"]})
    result = dict(action="采用", reason="沿用独审时段", affectedShots=[], usableEnd=None)
    if carry:
        schema["properties"]["confirmedCarryForward"] = {"type":"array","items":{"type":"string"}}
        result["confirmedCarryForward"] = []
    calls = []
    def start(req):
        calls.append(req)
        assert set(req.schema["required"]) == set(req.schema["properties"])
        validate(result, req.schema)
        return ExecOutcome(True, structured=result)
    executor = SimpleNamespace(strict_schema=True, start=start)
    monkeypatch.setattr(videosegment, "episode_expert", lambda *a: (executor, {}, {}, None))
    for _ in range(2):
        saved = videoreview.media_verdict(tmp_path, "d", "expert", "video_decision", tmp_path, "专家裁决", schema)
        assert saved["result"] == result
    assert len(calls) == 1 and schema["required"] == ["action", "reason"]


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
    q.retry("d", "A")  # The director's ordinary retry is explicit authorization too.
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


@pytest.mark.parametrize('entry', ['pause_resume', 'pause_resume_api', 'segment_retry'])
def test_manual_resume_resubmits_only_unknown_independent_review(setup, monkeypatch, entry):
    q = setup
    q.enqueue_batch('d', [body('A'), body('B')])
    folder = q.directory('d', 'A', 0)
    work = folder/'expert/work'
    work.mkdir(parents=True)
    (folder/'result.mp4').write_bytes(b'original video')
    (folder/'trial.json').write_bytes(canonical(dict(status='downloaded', task='original-h3',
                                                   sha256=sha256_bytes(b'original video'))))
    with q.db() as db:
        db.execute("UPDATE job SET state='审片中' WHERE segment='A'")
        db.execute("UPDATE job SET state='已采用' WHERE segment='B'")
        job = dict(db.execute("SELECT * FROM job WHERE segment='A'").fetchone())
    submissions = []
    def start(req):
        marker = req.workdir/f'api-dispatch-{req.attempt}.json'
        if marker.is_file():
            return ExecOutcome(False, error_class='submission_unknown')
        submissions.append(req.attempt)
        if req.attempt == 1:
            unknown_receipt(req.workdir, purpose='video_review')
            return ExecOutcome(False, error_class='submission_unknown')
        marker.write_bytes(canonical(dict(state='returned', purpose='video_review')))
        return ExecOutcome(True, structured=dict(decision='采用', reason='actual clip is usable',
            observations=['actual clip'], usableStart=0, usableEnd=1, localChange='', stateSecond=0.5))
    executor = SimpleNamespace(start=start, reads_images=True)
    monkeypatch.setattr(videoreview, 'frame_sheets', lambda *_: (
        dict(format=dict(duration='1'), streams=[dict(codec_type='video')]), [0.0, 0.5], []))
    monkeypatch.setattr(videosegment, 'prepare', lambda *_: (({}, {}, {}), []))
    monkeypatch.setattr(videosegment, 'generate', lambda *a, **k: pytest.fail('must not resubmit H3'))
    monkeypatch.setattr(videosegment, 'review', lambda *a: videoreview.visual_review(
        folder/'result.mp4', folder/'expert', executor, dict(model='test'), {}, {},
        receipt_name='independent-review.json'))
    q.execute(job, None, [], {})
    assert q.view('d')['jobs'][0]['state'] == '需处理'
    with q.db() as db:
        assert db.execute('SELECT count(*) FROM media_retry').fetchone()[0] == 0
    q.dispatch()
    assert submissions == [1]
    preserved = {p: p.read_bytes() for p in (folder/'result.mp4', folder/'trial.json', work/'api-dispatch-1.json')}
    if entry == 'pause_resume':
        q.pause('d', True)
        q.pause('d', False)
        q.pause('d', False)  # Repeated resume is not another submission authorization.
    elif entry == 'pause_resume_api':
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from workbench.videoapi import router
        app = FastAPI()
        app.include_router(router(q, False))
        with TestClient(app) as client:
            assert client.post('/api/video/d/pause/true').status_code == 200
            assert client.post('/api/video/d/pause/false').status_code == 200
            assert client.post('/api/video/d/pause/false').status_code == 200
    else:
        q.retry('d', 'A')
    assert mediarequests.attempt(work, 'video_review') == 2
    q.execute(job, None, [], {})
    assert submissions == [1, 2]
    assert [j['state'] for j in q.view('d')['jobs']] == ['已采用', '已采用']
    assert all(p.read_bytes() == original for p, original in preserved.items())
    q.execute(job, None, [], {})
    assert submissions == [1, 2]  # Successful opinion is reused.


def test_authorized_review_attempt_does_not_revert_to_older_unknown_receipt(tmp_path):
    unknown_receipt(tmp_path, purpose='video_review')
    mediarequests.authorize_retry(tmp_path, 'video_review')
    assert mediarequests.next_attempt(tmp_path, 'video_review') == 2
    (tmp_path/'api-dispatch-2.json').write_bytes(canonical(dict(state='returned', purpose='video_review')))
    assert mediarequests.next_attempt(tmp_path, 'video_review') == 3
    assert mediarequests.pending_media(tmp_path) == []


def test_restart_interrupted_review_receipt_recovers_only_on_manual_retry(setup, monkeypatch):
    import time
    q = setup
    q.enqueue_batch('d', [body('A'), body('B')])
    folder = q.directory('d', 'A', 0)
    work = folder / 'expert/work'
    work.mkdir(parents=True)
    video = b'e53 seg05 downloaded video'
    (folder / 'result.mp4').write_bytes(video)
    (folder / 'trial.json').write_bytes(canonical(dict(
        status='downloaded', task='2129528691730239489', sha256=sha256_bytes(video)
    )))
    # Exact E53 SEG05 shape: compatible API call received HTTP 200 headers in an earlier
    # server process and exited before writing transportError or totalMs.
    boot = getattr(mediarequests, 'PROCESS_STARTED_AT', time.time())
    prior_started = boot - 3600
    (work / 'api-dispatch-1.json').write_bytes(canonical(dict(
        attempt=1,
        clientRequestId='0b030e5f-bef2-46db-a03b-4909d5326b8c',
        effort='high',
        kind='review',
        model='deepseek-flash',
        protocol='openai',
        provider='api:84b70972-7110-4387-b51c-02e1bf349ad5',
        proxy='off',
        purpose='video_review',
        requestId=None,
        responseHeadersMs=796,
        runId='video-trial-056e602b952ef17d',
        startedAt=prior_started,
        state='submitted',
        status=200,
        streaming=False,
    )))
    # In-flight call in the CURRENT process and background/responses calls must still NOT be replaced.
    inflight_dir = folder / 'inflight_check'
    inflight_dir.mkdir()
    (inflight_dir / 'api-dispatch-1.json').write_bytes(canonical(dict(
        attempt=1, provider='api:test', purpose='video_review',
        startedAt=boot + 10, state='submitted', status=200,
    )))
    assert mediarequests.pending_request(inflight_dir, 'video_review') is None
    for extra in (dict(background=True), dict(api='responses')):
        bg_dir = folder / ('bg_' + '_'.join(extra))
        bg_dir.mkdir()
        (bg_dir / 'api-dispatch-1.json').write_bytes(canonical(dict(
            attempt=1, provider='api:test', purpose='video_review',
            startedAt=prior_started, state='submitted', **extra,
        )))
        assert mediarequests.pending_request(bg_dir, 'video_review') is None

    with q.db() as db:
        db.execute("UPDATE job SET state='审片中' WHERE segment='A'")
        db.execute("UPDATE job SET state='已采用' WHERE segment='B'")
        job = dict(db.execute("SELECT * FROM job WHERE segment='A'").fetchone())

    submissions = []

    def start(req):
        marker = req.workdir / f'api-dispatch-{req.attempt}.json'
        if marker.is_file() and json.loads(marker.read_bytes()).get('state') == 'submitted':
            return ExecOutcome(False, error_class='submission_unknown')
        submissions.append(req.attempt)
        marker.write_bytes(canonical(dict(state='returned', purpose='video_review')))
        return ExecOutcome(True, structured=dict(
            decision='采用', reason='usable clip', observations=['ok'],
            usableStart=0, usableEnd=1, localChange='', stateSecond=0.5,
        ))

    executor = SimpleNamespace(start=start, reads_images=True)
    monkeypatch.setattr(videoreview, 'frame_sheets', lambda *_: (
        dict(format=dict(duration='1'), streams=[dict(codec_type='video')]), [0.0, 0.5], []
    ))
    monkeypatch.setattr(videosegment, 'prepare', lambda *_: (({}, {}, {}), []))
    monkeypatch.setattr(videosegment, 'generate', lambda *a, **k: pytest.fail('must not resubmit video generation'))
    monkeypatch.setattr(videosegment, 'review', lambda *a: videoreview.visual_review(
        folder / 'result.mp4', folder / 'expert', executor, dict(model='test'), {}, {},
        receipt_name='independent-review.json',
    ))

    preserved = {p: p.read_bytes() for p in (folder / 'result.mp4', folder / 'trial.json', work / 'api-dispatch-1.json')}

    # Automatic execution after restart must stop at 需处理 without submitting a new review call.
    q.execute(job, None, [], {})
    assert q.view('d')['jobs'][0]['state'] == '需处理'
    assert submissions == []

    # Even if startedAt < PROCESS_STARTED_AT, if another worker still holds the purpose lock,
    # manual retry must refuse to authorize a duplicate attempt (zero resubmissions).
    with mediarequests.request_lock(work, 'video_review'):
        with pytest.raises(ValueError, match='处理中'):
            q.retry('d', 'A')
    assert mediarequests.attempt(work, 'video_review') == 1
    assert submissions == []
    assert q.view('d')['jobs'][0]['state'] == '需处理'
    assert all(p.read_bytes() == original for p, original in preserved.items())

    # Once no worker holds the lock, manual retry authorizes exactly one new review attempt
    # and preserves original video + receipt with zero video generation calls.
    q.retry('d', 'A')
    assert mediarequests.attempt(work, 'video_review') == 2
    with q.db() as db:
        job = dict(db.execute("SELECT * FROM job WHERE segment='A'").fetchone())
    q.execute(job, None, [], {})
    assert submissions == [2]
    assert [j['state'] for j in q.view('d')['jobs']] == ['已采用', '已采用']
    assert all(p.read_bytes() == original for p, original in preserved.items())


def test_manual_resume_cannot_resubmit_unknown_h3_submission(setup):
    q = setup
    q.enqueue_batch('d', [body('A')])
    folder = q.directory('d', 'A', 0)
    (folder/'expert/work').mkdir(parents=True)
    unknown_receipt(folder/'expert/work', purpose='video_review')
    (folder/'trial.json').write_bytes(canonical(dict(status='submitting', task=None)))
    with q.db() as db:
        db.execute("UPDATE job SET state='待核对' WHERE segment='A'")
    q.pause('d', True)
    with pytest.raises(ValueError, match='原视频'):
        q.pause('d', False)
    assert mediarequests.attempt(folder/'expert/work', 'video_review') == 1
    assert q.view('d')['paused']


def test_unknown_final_expert_decision_stops_automatic_loop(setup, monkeypatch):
    q = setup
    q.enqueue_batch('d', [body('A')])
    with q.db() as db:
        job = dict(db.execute("SELECT * FROM job WHERE segment='A'").fetchone())
    job['limitReason'] = 'review existing rounds'
    def unknown(*_):
        raise videoreview.MediaSubmissionUnknown('final expert result unknown')
    monkeypatch.setattr(q, 'decide_final_version', unknown)
    monkeypatch.setattr(q, 'defer_media', lambda *_: pytest.fail('unknown call must not automatically retry'))
    q.resume_final_decision(job)
    assert q.view('d')['jobs'][0]['state'] == '需处理'


def test_pre_submission_unknown_rework_and_state_frame_halt_and_recover_cleanly(setup, monkeypatch):
    from workbench import h3rework
    q = setup
    q.enqueue_batch('d', [body('A'), dict(segment='B', dependencies=[dict(source='A', slot=2, seconds=None, note='继承窗台状态')])])
    src = q.directory('d', 'A', 0)
    (src / 'expert/work').mkdir(parents=True)
    video = b'adopted source clip'
    (src / 'result.mp4').write_bytes(video)
    (src / 'trial.json').write_bytes(canonical(dict(status='downloaded', task='h3-a', sha256=sha256_bytes(video))))
    (src / 'expert/visual-review.json').write_bytes(canonical(dict(
        evidence=dict(sha256=sha256_bytes(video)),
        media=dict(format=dict(duration='4')),
        frameTimes=[0.5, 1.5],
        visualReview=dict(decision='采用', usableStart=0.0, usableEnd=4.0, stateSecond=None, reason='ok'),
    )))
    with q.db() as db:
        db.execute("UPDATE job SET state='已采用',adopted=? WHERE segment='A'", (str(src.relative_to(q.data)),))
        db.execute("UPDATE job SET state='生成中' WHERE segment='B'")
        job_b = dict(db.execute("SELECT * FROM job WHERE segment='B'").fetchone())

    state_calls, revise_calls = [], []

    def state_start(req):
        state_calls.append(req.attempt)
        if req.attempt == 1:
            unknown_receipt(req.workdir, req.attempt, purpose='video_state')
            return ExecOutcome(False, error_class='submission_unknown')
        (req.workdir / f'api-dispatch-{req.attempt}.json').write_bytes(canonical(dict(state='returned', purpose='video_state')))
        return ExecOutcome(True, structured=dict(seconds=1.5))

    def revise_start(req):
        revise_calls.append(req.attempt)
        if req.attempt == 1:
            unknown_receipt(req.workdir, req.attempt, purpose='revise')
            return ExecOutcome(False, error_class='submission_unknown')
        (req.workdir / f'api-dispatch-{req.attempt}.json').write_bytes(canonical(dict(state='returned', purpose='revise')))
        return ExecOutcome(True, structured=dict(edits=[dict(shot=1, before='MILO sits.', after='<Picture 2> MILO sits still.')]))

    def fake_state_frame(media, folder, sec, *_):
        (folder / 'state-1.png').write_bytes(b'png')
        return dict(file='state-1.png', seconds=sec, imageHash='ih1', sourceHash=sha256_bytes(video))

    monkeypatch.setattr(videosegment, 'load_segment', lambda *_: (
        dict(prompt='subject_definitions: <Picture 1> <Picture 2>\ndetailed_description:\n[Shot 1] (0-5s) MILO sits.\noverall_soundscape: quiet room', refs=[dict(label='图片1', assetId='a1'), dict(label='图片2', assetId='a2')],
             params=dict(seed=1, instanceType='default')),
        dict(a1=dict(id='a1', name='1.png', path='1.png', kind='image'), a2=dict(id='a2', name='2.png', path='2.png', kind='image')),
        {'1.png': b'1', '2.png': b'2'},
    ))
    monkeypatch.setattr(videoreview, 'state_frame', fake_state_frame)
    monkeypatch.setattr(videosegment, 'episode_expert', lambda data, delivery, role='expert', stage='package': (
        (SimpleNamespace(start=revise_start, reads_images=False), dict(model='test'), {}, q.root)
        if role == 'create'
        else (SimpleNamespace(start=state_start, reads_images=False), dict(model='test'), {}, q.root)
    ))
    monkeypatch.setattr(videosegment, 'generate', lambda *a, **k: (_ for _ in ()).throw(videosegment.CloudCapacity('stop before cloud')))

    # 1) Unknown pick_source_time halts without auto-retry
    q.execute(job_b, dict(name='acc', key='k', site='s', pool=''), json.loads(job_b['deps']), {'A': src})
    assert q.view('d')['jobs'][1]['state'] == '需处理'
    assert state_calls == [1] and revise_calls == []
    with q.db() as db:
        assert db.execute('SELECT count(*) FROM media_retry').fetchone()[0] == 0

    # Manual retry unlocks pick_source_time -> next hits unknown h3rework and halts again
    q.retry('d', 'B')
    with q.db() as db:
        job_b = dict(db.execute("SELECT * FROM job WHERE segment='B'").fetchone())
        assert job_b['state'] == '排队中'
        db.execute("UPDATE job SET state='生成中' WHERE segment='B'")
        job_b['state'] = '生成中'
    q.execute(job_b, dict(name='acc', key='k', site='s', pool=''), json.loads(job_b['deps']), {'A': src})
    seen = q.view('d')['jobs'][1]
    assert state_calls == [1, 2] and revise_calls == [1], (seen['state'], seen['error'])
    assert seen['state'] == '需处理'

    # Manual pause -> resume unlocks h3rework -> reaches generate cleanly!
    q.pause('d', True)
    q.pause('d', False)
    with q.db() as db:
        job_b = dict(db.execute("SELECT * FROM job WHERE segment='B'").fetchone())
        assert job_b['state'] == '排队中'
        db.execute("UPDATE job SET state='生成中' WHERE segment='B'")
        job_b['state'] = '生成中'
    job_b['workflow'] = 'wf'
    q.execute(job_b, dict(name='acc', key='k', site='s', pool=''), json.loads(job_b['deps']), {'A': src})
    assert state_calls == [1, 2] and revise_calls == [1, 2]
    final = q.view('d')['jobs'][1]
    assert final['state'] == '排队中', final['error']  # Reached CloudCapacity cleanly after prepare!
