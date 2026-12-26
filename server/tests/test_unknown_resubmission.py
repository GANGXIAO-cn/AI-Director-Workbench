"""Explicit recovery of closed compatible requests; no paid provider calls."""
import json

import httpx
import pytest

from helpers import Env
from test_api_selection_recovery import connection, transport
from test_continuous_wake import run_record
from workbench.continuous import Halt
from workbench.db import transaction
from workbench.errors import Conflict, Rejected


def interrupted_run(tmp_path, monkeypatch):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    api = connection(wb)
    aid = env.art(eid, 'story')['id']
    wb.save_stage_executor(aid, 'create', api, 'first')
    calls = []
    def disconnect(req):
        calls.append(req)
        raise httpx.RemoteProtocolError('incomplete response', request=req)
    transport(monkeypatch, disconnect)
    rid = wb.create_task(eid, 'story', '起草')['runId']
    wb.execute_run(rid)
    marker = next(wb.store.run_dir(rid).rglob('api-dispatch-*.json'))
    return env, eid, aid, rid, marker, calls


def test_explicit_replacement_keeps_receipt_is_idempotent_and_uses_current_selection(tmp_path, monkeypatch):
    env, eid, aid, rid, marker, calls = interrupted_run(tmp_path, monkeypatch)
    wb = env.wb
    before = marker.read_bytes()
    wb.save_stage_executor(aid, 'create', 'codex')
    with pytest.raises(Conflict):
        wb.retry_run(rid)
    assert len(calls) == 1 and not env.codex.calls
    child = wb.retry_run(rid, resubmit_unknown=True, command_id='explicit')
    assert wb.retry_run(rid, resubmit_unknown=True, command_id='explicit') == child
    with pytest.raises(Conflict):
        wb.retry_run(rid, resubmit_unknown=True, command_id='duplicate-click')
    manifest = wb.run_manifest(child['runId'])['manifest']
    assert manifest['provider'] == 'codex'
    assert manifest['unknownResubmission']['sourceRunId'] == rid
    assert manifest['unknownResubmission']['originalState'] == 'submission_unknown'
    assert marker.read_bytes() == before
    wb.execute_run(child['runId'])
    assert len(calls) == 1 and len(env.codex.calls) == 1
    with env.db() as db:
        old = db.execute('SELECT status,reason FROM run WHERE id=?', (rid,)).fetchone()
        assert old['status'] == 'failed' and old['reason'].startswith('submission_unknown → 已重试为 ')


def test_continuous_resume_claims_replacement_without_automatic_resubmission(tmp_path, monkeypatch):
    env, eid, aid, rid, marker, calls = interrupted_run(tmp_path, monkeypatch)
    wb = env.wb
    cid = run_record(env, eid)
    wb._continuous_cursor(cid, queue=[rid], ownedRuns=[rid], runId=rid)
    with pytest.raises(Halt):
        wb._continuous_execute(cid)
    assert wb._continuous_record(cid)['state'] == 'failed'
    assert wb.continuous_view(eid)['execution']['canResubmitUnknown']
    assert len(calls) == 1
    wb.save_stage_executor(aid, 'create', 'codex')
    child = wb.retry_run(rid, resubmit_unknown=True, command_id='manual')['runId']
    # The HTTP retry command can finish before the subsequent resume request.
    wb.execute_run(child)
    monkeypatch.setattr(wb, '_advance_continuous', lambda cid: wb._continuous_record(cid))
    resumed = wb.resume_continuous(cid, 'resume')
    assert resumed['cursor']['runId'] == child
    assert child in resumed['cursor']['ownedRuns']
    assert not resumed['cursor'].get('userDrafts')
    wb._continuous_execute(cid)
    assert len(calls) == 1 and len(env.codex.calls) == 1


@pytest.mark.parametrize('blocked', ['responses', 'running', 'no_receipt'])
def test_replacement_does_not_bypass_background_or_live_requests(tmp_path, monkeypatch, blocked):
    env, eid, aid, rid, marker, calls = interrupted_run(tmp_path, monkeypatch)
    wb = env.wb
    if blocked == 'responses':
        receipt = json.loads(marker.read_bytes())
        receipt.update(api='responses', background=True, responseId='resp_existing123')
        marker.write_text(json.dumps(receipt))
    elif blocked == 'running':
        with transaction(wb.db_path) as db:
            db.execute("UPDATE run SET status='running' WHERE id=?", (rid,))
    else:
        receipt = json.loads(marker.read_bytes())
        receipt['state'] = 'returned'
        marker.write_text(json.dumps(receipt))
    with pytest.raises(Conflict):
        wb.retry_run(rid, resubmit_unknown=True)
    with pytest.raises(Rejected):
        wb.retry_run(rid, resubmit_unknown='true')
    assert len(calls) == 1


def test_responses_disconnect_before_response_id_allows_explicit_resubmission(tmp_path, monkeypatch):
    env, eid, aid, rid, marker, calls = interrupted_run(tmp_path, monkeypatch)
    wb = env.wb
    receipt = json.loads(marker.read_bytes())
    receipt.update(api='responses', background=True, errorPhase='response_headers')
    receipt.pop('responseId', None)
    marker.write_text(json.dumps(receipt))
    cid = run_record(env, eid)
    wb._continuous_cursor(cid, queue=[rid], ownedRuns=[rid], runId=rid)
    with pytest.raises(Halt):
        wb._continuous_execute(cid)
    assert wb._continuous_record(cid)['state'] == 'failed'
    assert wb.continuous_view(eid)['execution']['canResubmitUnknown']
    wb.save_stage_executor(aid, 'create', 'codex')
    child = wb.retry_run(rid, resubmit_unknown=True, command_id='manual-responses-no-id')['runId']
    wb.execute_run(child)
    assert len(calls) == 1 and len(env.codex.calls) == 1
