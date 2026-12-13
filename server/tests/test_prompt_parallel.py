"""Bounded 09 dispatch with real task creation, validation and checkpoints."""
import json
import threading

import pytest

from helpers import Env
from test_segmentwriting import segment_text
from workbench.executors.base import ExecOutcome
from workbench.executors.fake import sections


def episode(tmp_path, count=5):
    env = Env(tmp_path)
    ids = [f'G{i:02}' for i in range(1, count+1)]
    case = env.full_episode(segments={sid:[8000] for sid in ids}, through_plan=True, deliver=False)
    job = env.wb.create_task(case['eid'], 'prompts', '逐段起草', prompt_images=False,
                             executor={'create':{'provider':'codex'}})
    return env, case['eid'], job, ids


def identity(req):
    packet = sections(req.prompt)
    sid, = json.loads(packet['prompt_scaffold'])
    assert {shot['segment'] for shot in json.loads(packet['plan_layout'])['shots']} == {sid}
    return sid


def reply(req):
    return ExecOutcome(True, text=segment_text(req, 'The dog steps forward.'))


def test_parallel_segments_overlap_and_merge_in_order(tmp_path):
    env, eid, job, ids = episode(tmp_path)
    seen, completed, active = [], [], set()
    second = threading.Event()
    lock = threading.Lock()
    peak = 0

    def write(req):
        nonlocal peak
        sid = identity(req)
        with lock:
            seen.append(sid)
            active.add(sid)
            peak = max(peak, len(active))
        if sid == ids[0]:
            second.wait(2)
        result = reply(req)
        with lock:
            active.remove(sid)
            completed.append(sid)
        if sid == ids[1]:
            second.set()
        return result

    env.codex.script = [write] * len(ids)
    env.drain(job['runId'])
    assert seen == ids
    assert peak == 2 and completed[0] == ids[1]
    version, = env.art(eid, 'prompts')['versions']
    assert list(version['content']['segments']) == ids
    assert len({req.workdir for req in env.codex.calls if req.run_id == job['runId']}) == len(ids)


def checkpoints(env, job):
    with env.db() as db:
        return dict(db.execute("SELECT segment,fields FROM prompt_segment_result WHERE task_id=?",
                              (job['taskId'],)))


def test_failed_first_segment_keeps_second_and_stops_admission(tmp_path):
    env, eid, job, ids = episode(tmp_path)
    both = threading.Barrier(2, timeout=5)
    calls = []

    def write(req):
        sid = identity(req)
        calls.append(sid)
        if len(calls) <= 2:
            both.wait()
            if sid == ids[0]:
                return ExecOutcome(False, error_class='timeout')
        return reply(req)

    env.codex.script = [write] * (len(ids)+1)
    env.drain(job['runId'])
    assert calls == ids[:2] and not env.art(eid, 'prompts')['versions']
    saved = checkpoints(env, job)
    assert list(saved) == ids[1:2]
    retry = env.wb.retry_run(job['runId'])
    env.drain(retry['runId'])
    assert calls == [*ids[:2], ids[0], *ids[2:]]
    assert checkpoints(env, job)[ids[1]] == saved[ids[1]]
    version, = env.art(eid, 'prompts')['versions']
    assert list(version['content']['segments']) == ids


def test_pause_during_pair_drains_and_resumes_without_resubmission(tmp_path, monkeypatch):
    from test_continuous_wake import run_record
    from workbench.continuous import Halt

    env, eid, job, ids = episode(tmp_path)
    wb, rid = env.wb, job['runId']
    cid = run_record(env, eid, stage='prompts')
    calls = []
    both = threading.Barrier(2, timeout=5)

    def write(req):
        sid = identity(req)
        calls.append(sid)
        if sid in ids[:2]:
            both.wait()
            if sid == ids[1]:
                wb.pause_continuous(cid)
        return reply(req)

    env.codex.script = [write] * len(ids)
    with pytest.raises(Halt):
        wb._continuous_execute(cid, rid)
    assert wb._continuous_record(cid)['state'] == 'paused'
    assert calls == ids[:2] and rid not in wb.pending_runs()
    assert sorted(checkpoints(env, job)) == ids[:2]
    assert not env.art(eid, 'prompts')['versions']
    monkeypatch.setattr(wb, '_advance_continuous', wb._continuous_execute)
    wb.resume_continuous(cid, command_id='resume-pair')
    assert calls == ids and sorted(checkpoints(env, job)) == ids
    assert len(env.art(eid, 'prompts')['versions']) == 1


@pytest.mark.parametrize('interrupted', [(1,), (1, 2)])
def test_receipts_survive_interruption_in_either_worker(tmp_path, monkeypatch, interrupted):
    from workbench import intake

    env, eid, job, ids = episode(tmp_path, 2)
    calls = []
    both = threading.Barrier(2, timeout=5)
    save = intake.save

    def write(req):
        calls.append(identity(req))
        both.wait()
        return reply(req)

    def interrupt(req, result):
        save(req, result)
        if int(req.workdir.parent.name[-2:]) in interrupted:
            raise OSError('收稿落盘后中断')

    env.codex.script = [write, write]
    with monkeypatch.context() as patch:
        patch.setattr(intake, 'save', interrupt)
        env.drain(job['runId'])
    assert calls == ids and len(checkpoints(env, job)) == 2-len(interrupted)
    retry = env.wb.retry_run(job['runId'])
    assert retry['runId'] == job['runId']
    env.drain(retry['runId'])
    assert [identity(req) for req in env.codex.calls if req.run_id == job['runId']] == ids
    assert len(env.art(eid, 'prompts')['versions']) == 1


def test_cli_stop_visits_both_processes_without_stopping_other_runs(monkeypatch):
    from types import SimpleNamespace
    from workbench.executors import cli

    sent = []
    registry = {(rid, pid): SimpleNamespace(pid=pid, wait=lambda timeout: None)
                for rid, pid in [('one', 101), ('one', 102), ('other', 103)]}
    registry['audio'] = SimpleNamespace(pid=104, wait=lambda timeout: None)
    monkeypatch.setattr(cli, 'RUNNING', registry)
    monkeypatch.setattr(cli.os, 'killpg', lambda pid, sig: sent.append(pid))
    assert cli.stop('one') and sent == [101, 102]
    assert cli.stop('audio') and sent == [101, 102, 104]
    assert not cli.stop('missing')


def test_two_accepted_segments_resume_by_original_response_ids(tmp_path, monkeypatch):
    from workbench.executors import responses_api

    env, eid, job, ids = episode(tmp_path, 2)
    rid = job['runId']
    both = threading.Barrier(2, timeout=5)
    retrieved = []

    def submit(req):
        sid = identity(req)
        receipt = dict(api='responses', state='submitted', responseId='resp_'+sid, provider='codex',
                       binding='offline', runId=rid, purpose=req.purpose, attempt=req.attempt,
                       replyFormat=req.reply_format)
        (req.workdir / 'api-dispatch-1.json').write_text(json.dumps(receipt))
        both.wait()
        return ExecOutcome(False, error_class='submission_unknown', diagnostic='已受理')

    def retrieve(req, receipt, key):
        retrieved.append((receipt['responseId'], identity(req)))
        receipt.update(state='returned', responseStatus='completed')
        (req.workdir / 'api-dispatch-1.json').write_text(json.dumps(receipt))
        return reply(req)

    env.codex.script = [submit, submit]
    env.drain(rid)
    assert not env.art(eid, 'prompts')['versions']
    monkeypatch.setattr(env.codex, 'config', lambda:dict(binding='offline', auth='none'), raising=False)
    monkeypatch.setattr(responses_api, 'retrieve_background', retrieve)
    assert env.wb.retry_run(rid)['runId'] == rid
    env.drain(rid)
    assert retrieved == [('resp_'+sid, sid) for sid in ids]
    assert [identity(req) for req in env.codex.calls if req.run_id == rid] == ids
    assert len(env.art(eid, 'prompts')['versions']) == 1


@pytest.mark.parametrize('accepted_first', [False, True])
def test_timeout_and_accepted_request_recover_separately(tmp_path, monkeypatch, accepted_first):
    from workbench.executors import responses_api

    env, eid, job, ids = episode(tmp_path, 2)
    rid = job['runId']
    both = threading.Barrier(2, timeout=5)
    retrieved, sent = [], []

    def submit(req):
        sid = identity(req)
        sent.append(sid)
        pending = sid == ids[1]
        receipt = dict(api='responses', state='submitted' if pending else 'returned',
                       responseId='resp_'+sid, provider='codex', binding='offline', runId=rid,
                       purpose=req.purpose, attempt=req.attempt, replyFormat=req.reply_format)
        (req.workdir / 'api-dispatch-1.json').write_text(json.dumps(receipt))
        both.wait()
        if pending != accepted_first:
            threading.Event().wait(.03)
        return ExecOutcome(False, error_class='submission_unknown' if pending else 'timeout',
                           diagnostic='已受理' if pending else '写作超时')

    def retrieve(req, receipt, key):
        retrieved.append((receipt['responseId'], identity(req)))
        receipt.update(state='returned', responseStatus='completed')
        (req.workdir / 'api-dispatch-1.json').write_text(json.dumps(receipt))
        return reply(req)

    def retry(req):
        sent.append(identity(req))
        return reply(req)

    env.codex.script = [submit, submit, retry]
    env.drain(rid)
    monkeypatch.setattr(env.codex, 'config', lambda:dict(binding='offline', auth='none'), raising=False)
    monkeypatch.setattr(responses_api, 'retrieve_background', retrieve)
    assert env.wb.retry_run(rid)['runId'] == rid
    env.drain(rid)
    assert retrieved == [('resp_G02', 'G02')] and sent == ids
    assert list(checkpoints(env, job)) == ['G02']
    with env.db() as db:
        run = db.execute('SELECT status,reason,diagnostic FROM run WHERE id=?', (rid,)).fetchone()
        assert tuple(run) == ('failed', 'timeout', 'G01：写作超时')
    assert not env.art(eid, 'prompts')['versions']
    env.drain(env.wb.retry_run(rid)['runId'])
    assert sent == ['G01', 'G02', 'G01'] and retrieved == [('resp_G02', 'G02')]
    assert len(env.art(eid, 'prompts')['versions']) == 1
