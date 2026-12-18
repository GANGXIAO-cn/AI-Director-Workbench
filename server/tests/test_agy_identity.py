from pathlib import Path

from helpers import Env
from workbench.executors import agy_identity
from workbench.executors.cli import AntigravityExecutor


def test_native_banner_ignores_transient_signed_out_and_requires_account():
    text = 'Welcome to the Antigravity CLI. You are currently not signed in.\r\nSigning in...'
    assert agy_identity.account_banner(text) is None
    assert agy_identity.account_banner(text + '\x1b[8AAntigravity CLI 1.5.10\n'
                                       '\x1b[36D ▀▀▀ test@example.invalid (Google AI Pro)\r\n') == 'test@example.invalid'
    assert agy_identity.account_banner('error for test@example.invalid') is None


def test_verify_never_submits_input_or_accepts_onboarding(tmp_path):
    import sys
    script = tmp_path/'agy'
    script.write_text(f'#!{sys.executable}\n'
                      'import sys,select,time\n'
                      'assert len(sys.argv)==1\n'
                      'print("Terms of Service & Data Use",flush=True)\n'
                      'if select.select([sys.stdin],[],[],1)[0]: raise RuntimeError("unexpected input")\n'
                      'time.sleep(3)\n')
    script.chmod(0o700)
    value = agy_identity.verify(script, {}, timeout=2)
    assert value['authenticated'] is None
    assert '首次使用' in value['diagnostic']


def test_verified_account_shared_with_picker_without_repeated_cli_launch(tmp_path, monkeypatch):
    env = Env(tmp_path); wb = env.wb
    executor = AntigravityExecutor()
    monkeypatch.setattr(executor, 'binary', lambda: Path('/test/agy'))
    wb.executors['antigravity'] = executor
    calls = []
    def verify(binary, settings):
        calls.append((binary, settings))
        return dict(authenticated=True, accountLabel='test@example.invalid')
    monkeypatch.setattr(agy_identity, 'verify', verify)
    monkeypatch.setattr(wb, 'clock', lambda: 1000)
    assert wb.executor_identity('antigravity')['authenticated'] is None
    assert wb.verify_executor_identity('antigravity')['authenticated'] is True
    for _ in range(3):
        assert wb.executor_identity('antigravity')['accountLabel'] == 'test@example.invalid'
    assert len(calls) == 1
    monkeypatch.setattr(wb, 'clock', lambda: 1301)
    assert wb.executor_identity('antigravity')['authenticated'] is None
    assert wb.executor_identity('antigravity')['lastVerifiedAccount'] == 'test@example.invalid'
    # A subsequent failed verification must not continue to claim a fresh login.
    monkeypatch.setattr(agy_identity, 'verify', lambda *a: dict(authenticated=None, accountLabel=None))
    assert wb.verify_executor_identity('antigravity')['authenticated'] is None
    assert 'lastVerifiedAccount' not in wb.executor_identity('antigravity')


def waiting_writer(tmp_path, monkeypatch):
    from test_continuous_wake import auth_failure
    env = Env(tmp_path)
    wb = env.wb
    clock = [1000.]
    monkeypatch.setattr(wb, 'clock', lambda: clock[0])
    plan = wb.executor_defaults()
    plan['create'] = dict(provider='antigravity', model=None, effort=None)
    _, eid = env.new_episode(plan=plan)
    env.ag.script = [auth_failure] * 2
    result = wb.start_continuous(eid, command_id='start')
    assert result['state'] == 'waiting_external'
    assert result['cursor']['blocks'][0]['provider'] == 'antigravity'
    return env, login_worker(env, monkeypatch), result['id'], clock


def login_worker(env, monkeypatch):
    from workbench.app import Worker
    wb = env.wb
    executor = AntigravityExecutor()
    monkeypatch.setattr(executor, 'binary', lambda: Path('/mock/agy'))
    monkeypatch.setattr(executor, 'start', env.ag.start)
    monkeypatch.setattr(executor, 'probe', env.ag.probe)
    wb.executors['antigravity'] = executor
    monkeypatch.setattr(wb, '_advance_continuous', wb._continuous_execute)
    return Worker(wb, inline=True)


def test_manual_verification_wakes_waiter_despite_cached_unknown(tmp_path, monkeypatch):
    env, worker, cid, clock = waiting_writer(tmp_path, monkeypatch)
    wb = env.wb
    before = len(env.ag.calls)
    worker.continue_changed()
    assert wb._continuous_record(cid)['state'] == 'waiting_external'
    clock[0] += 1
    monkeypatch.setattr(agy_identity, 'verify', lambda *a: dict(authenticated=True, accountLabel='test@example.invalid'))
    wb.verify_executor_identity('antigravity')
    worker.continue_changed()
    worker.continue_changed()
    assert len(env.ag.calls) == before + 1
    assert not wb._continuous_record(cid)['cursor']['queue']


def test_timer_probes_login_without_writing_until_success(tmp_path, monkeypatch):
    env, worker, cid, clock = waiting_writer(tmp_path, monkeypatch)
    wb = env.wb
    checks = []
    def verify(binary, settings):
        checks.append(binary)
        return dict(authenticated=True if len(checks)>1 else None, accountLabel='test@example.invalid')
    monkeypatch.setattr(agy_identity, 'verify', verify)
    before = len(env.ag.calls)
    clock[0] += 30
    worker.poll_recovery()
    clock[0] += 30
    worker.poll_recovery()
    assert len(checks) == 1 and len(env.ag.calls) == before
    assert not any(wb._continuous_record(cid)['cursor']['wakeCounts'].values())
    clock[0] += 30
    worker.poll_recovery()
    clock[0] += 60
    worker.poll_recovery()
    assert len(checks) == 2 and len(env.ag.calls) == before + 1
    assert list(wb._continuous_record(cid)['cursor']['wakeCounts'].values()) == [1]
    assert not wb._continuous_record(cid)['cursor']['queue']
    assert not env.codex.calls and not env.images.sent


def test_old_success_and_changed_connection_cannot_wake_writer(tmp_path, monkeypatch):
    env, worker, cid, clock = waiting_writer(tmp_path, monkeypatch)
    wb = env.wb
    before = len(env.ag.calls)
    wb.put_setting('identity:antigravity', dict(
        executable='/mock/agy', connectionRevision=0, checkedAt=990,
        identity=dict(authenticated=True, accountLabel='old@example.invalid')))
    checks = []
    def verify(binary, settings):
        checks.append(settings)
        if len(checks) == 1:
            wb.save_executor_connection('antigravity', 0, proxy='off')
        return dict(authenticated=True, accountLabel='new@example.invalid')
    monkeypatch.setattr(agy_identity, 'verify', verify)
    worker.continue_changed()
    assert len(env.ag.calls) == before
    clock[0] += 61
    worker.poll_recovery()
    assert len(checks) == 1 and len(env.ag.calls) == before
    assert wb._continuous_record(cid)['state'] == 'waiting_external'
    clock[0] += 61
    worker.poll_recovery()
    assert checks[1]['HTTPS_PROXY'] == ''
    assert len(env.ag.calls) == before + 1


def test_timer_is_nonblocking_and_pause_wins_during_login(tmp_path, monkeypatch):
    from threading import Event
    from workbench.app import Worker
    env, _, cid, clock = waiting_writer(tmp_path, monkeypatch)
    wb = env.wb
    worker = Worker(wb)
    started, release = Event(), Event()
    checks = []
    def verify(*args):
        checks.append(1)
        started.set()
        assert release.wait(5)
        return dict(authenticated=True, accountLabel='test@example.invalid')
    monkeypatch.setattr(agy_identity, 'verify', verify)
    before = len(env.ag.calls)
    try:
        clock[0] += 30
        worker.poll_recovery()
        assert started.wait(5)
        pending = worker._login_check
        worker.poll_recovery()
        assert pending is worker._login_check
        assert wb.pause_continuous(cid)['state'] == 'paused'
        release.set()
        pending.result(timeout=5)
        clock[0] += 360
        worker.poll_recovery()
        worker._login_check.result(timeout=5)
        assert wb._continuous_record(cid)['state'] == 'paused'
        assert len(env.ag.calls) == before and len(checks) == 1
    finally:
        release.set()
        worker.continuous_pool.shutdown()
        worker.pool.shutdown()


def test_two_publish_waiters_share_check_and_only_retry_publish(tmp_path, monkeypatch):
    import pytest
    from test_continuous_wake import auth_failure, run_record
    from workbench.continuous import Halt
    env = Env(tmp_path)
    wb = env.wb
    waiting = {}
    for code in ("E01", "E02"):
        case = env.full_episode(code=code, segments={"G01":[8000]}, through_plan=True)
        eid = case["eid"]
        vid, _ = env.save_adopt(eid, "prompts", env.prompts_for(case["plan"], case["img"]["versionId"]))
        env.review_segments(vid, ["G01"])
        wb.open_stage(eid, "publish")
        wb.save_stage_executor(env.art(eid, "publish")["id"], "create", "antigravity")
        cid = run_record(env, eid, stage="publish", phase="draft")
        rid = wb.create_task(eid, "publish", "起草发布文案")["runId"]
        env.ag.script = [auth_failure] * 2
        with pytest.raises(Halt):
            wb._continuous_execute(cid, rid)
        assert wb._continuous_record(cid)["state"] == "waiting_external"
        waiting[eid] = (cid, vid)
    before = len(env.ag.calls), len(env.codex.calls), env.images.sent
    worker = login_worker(env, monkeypatch)
    calls = []
    def login(*args):
        calls.append(1)
        return dict(authenticated=True, accountLabel="test@example.invalid")
    monkeypatch.setattr(agy_identity, "verify", login)
    worker.poll_recovery()
    worker.poll_recovery()
    assert calls == [1]
    assert (len(env.ag.calls),len(env.codex.calls),env.images.sent) == (before[0]+2,*before[1:])
    for eid, (cid, vid) in waiting.items():
        assert wb._continuous_record(cid)["cursor"]["queue"] == []
        assert env.art(eid, "prompts")["adopted_version_id"] == vid
        assert len(env.art(eid, "publish")["versions"]) == 1
