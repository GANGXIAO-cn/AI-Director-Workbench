"""07 director-authorized retries, with real worksheet batches and offline providers."""
import pytest

from test_continuous_images import fixture
from workbench.errors import Conflict
from workbench.images import ImageOutcome, png_bytes


@pytest.fixture
def waiting(tmp_path, monkeypatch):
    env, eid, _ = fixture(tmp_path)
    wb = env.wb
    env.save_adopt(eid, 'asset_design', dict(strategy='lightweight', assets=[
        dict(id=key, kind='prop', title=name, description=name, imagePrompt=name, sceneIds=['场01'])
        for key, name in [('chair','网球裁判高椅'), ('bucket','空塑料球桶'), ('ball','黄色网球')]
    ]), 'tennis')
    finished = []
    monkeypatch.setattr(wb, '_continuous_finish_stages', lambda cid: finished.append(cid) or False)
    env.images.remote_status = False
    env.images.in_flight = lambda rid: False
    env.images.cannot_retrieve = lambda rid: False
    env.images.inspect = lambda rid: ImageOutcome('unknown', error='连接中断')
    env.images.script = ['disconnect', 'timeout', 'ok']
    run = wb.start_continuous(eid, target_stage='delivery', command_id='start')
    assert run['state'] == 'waiting_external', run['reason']
    cid = run['id']
    assert env.images.sent == 3 and not finished
    adopted = wb._need(eid, 'ball')['adopted_version_id']
    assert adopted
    now = wb.clock()
    monkeypatch.setattr(wb, 'clock', lambda: now + 31)
    assert wb.changed_continuous_runs() == []
    assert env.images.sent == 3
    return env, eid, cid, adopted, finished


def targets(wb, eid):
    return {t['key']: t['requestId'] for t in wb.continuous_view(eid)['assetRetries']}


@pytest.mark.parametrize('all_at_once', [True, False])
def test_retry_only_selected_then_continue(waiting, all_at_once):
    env, eid, cid, adopted, finished = waiting
    wb = env.wb
    original = targets(wb, eid)
    assert set(original) == {'chair', 'bucket'}
    selected = list(original.values()) if all_at_once else [original['chair']]
    wb.resume_continuous_precheck(cid, retry_asset_requests=selected)
    wb.resume_continuous(cid, 'click', retry_asset_requests=selected)
    assert env.images.sent == 3 + len(selected)
    wb.resume_continuous(cid, 'click', retry_asset_requests=selected)
    with pytest.raises(Conflict):
        wb.resume_continuous(cid, 'stale', retry_asset_requests=list(original.values()))
    assert env.images.sent == 3 + len(selected)
    if not all_at_once:
        assert not finished and targets(wb, eid) == {'bucket': original['bucket']}
        wb.resume_continuous(cid, 'second', retry_asset_requests=[original['bucket']])
    assert env.images.sent == 5 and finished == [cid]
    assert wb._need(eid, 'ball')['adopted_version_id'] == adopted
    assert not targets(wb, eid)
    for key, rid in original.items():
        bid, = wb._continuous_record(cid)['cursor']['images'][key]['batchIds']
        old, new = wb.batch_view(bid)['requests']
        assert old['id'] == new['replaces_id'] == rid and old['state'] == 'unknown'
        assert new['state'] == 'succeeded' and new['asset_version_id'] == wb._need(eid, key)['adopted_version_id']


def test_scope_and_status_are_rechecked_before_any_write(waiting, monkeypatch):
    env, eid, cid, _, _ = waiting
    wb = env.wb
    ids = list(targets(wb, eid).values())
    before = wb._continuous_record(cid)
    now = wb.clock()
    with monkeypatch.context() as m:
        m.setattr(wb, 'clock', lambda: now - 15)
        assert not targets(wb, eid)
    for invalid in ([], [ids[0], ids[0]], [ids[0], 'another-episode'], 'all'):
        with pytest.raises(Conflict):
            wb.resume_continuous(cid, 'invalid', retry_asset_requests=invalid)
    env.images.in_flight = lambda rid: True
    assert not targets(wb, eid)
    with pytest.raises(Conflict):
        wb.resume_continuous(cid, 'live', retry_asset_requests=ids)
    env.images.in_flight = lambda rid: False
    assert wb._continuous_record(cid) == before
    with env.db() as db:
        assert not db.execute("SELECT 1 FROM image_request WHERE replaces_id IS NOT NULL").fetchone()
        assert not db.execute("SELECT 1 FROM command WHERE command_id IN ('invalid','live')").fetchone()
    wb._continuous_cursor(cid, progressStage='plan')
    assert not targets(wb, eid)
    wb._continuous_cursor(cid, progressStage='asset_design')
    wb.pause_continuous(cid)
    assert not targets(wb, eid)
    with pytest.raises(Conflict):
        wb.resume_continuous(cid, 'paused', retry_asset_requests=ids)
    assert env.images.sent == 3


def test_after_deadline_director_can_resume_only_one(waiting):
    env, eid, cid, _, finished = waiting
    wb = env.wb
    ids = targets(wb, eid)
    assert wb.changed_continuous_runs(wb.clock()+7201) == []
    assert wb._continuous_record(cid)['state'] == 'failed' and targets(wb, eid) == ids
    wb.resume_continuous(cid, 'one', retry_asset_requests=[ids['chair']])
    assert targets(wb, eid) == {'bucket': ids['bucket']}
    assert env.images.sent == 4 and not finished


def test_original_lands_after_authorization_before_network_send(waiting, monkeypatch):
    from contextlib import contextmanager
    from workbench.apiimages import OpenAIImageAPIProvider
    env, eid, cid, _, finished = waiting
    wb = env.wb
    ids = targets(wb, eid)
    bid = wb._continuous_record(cid)['cursor']['images']['chair']['pendingBatch']
    batch = wb.batch_view(bid)
    old, = batch['requests']
    data = png_bytes(*map(int, batch['size'].split('x')))
    new_provider = OpenAIImageAPIProvider(wb.store.root / 'new-route')
    wb.image_providers_map[new_provider.name] = new_provider
    monkeypatch.setattr(wb, '_current_image_route', lambda b, item: dict(
        provider=new_provider.name, model='new-model', size=b['size'], quality='low'))
    @contextmanager
    def slot():
        env.images.inspect = lambda rid: ImageOutcome('succeeded', data, 'late') if rid == old['local_request_id'] else None
        yield
    monkeypatch.setattr(new_provider, 'slot', slot)
    monkeypatch.setattr(new_provider, '_submit', lambda _: pytest.fail('late original must win'))
    wb.resume_continuous(cid, 'late', retry_asset_requests=[ids['chair']])
    original, cancelled = wb.batch_view(bid)['requests']
    assert original['state'] == 'succeeded' and original['provider_request_id'] == 'late'
    assert cancelled['state'] == 'cancelled' and cancelled['submitted_at'] is None
    assert wb._need(eid, 'chair')['adopted_version_id'] == original['asset_version_id']
    assert env.images.sent == 3 and not finished


def test_disconnect_again_needs_fresh_authorization_and_keeps_auto_budget(waiting, monkeypatch):
    env, eid, cid, _, finished = waiting
    wb = env.wb
    rid = targets(wb, eid)['chair']
    bid = wb._continuous_record(cid)['cursor']['images']['chair']['pendingBatch']
    env.images.script = ['disconnect']
    wb.resume_continuous(cid, 'one', retry_asset_requests=[rid])
    now = wb.clock()
    monkeypatch.setattr(wb, 'clock', lambda: now + 31)
    assert wb.changed_continuous_runs() == []
    assert env.images.sent == 4 and not finished
    latest = targets(wb, eid)['chair']
    assert latest != rid
    with pytest.raises(Conflict):
        wb.resume_continuous(cid, 'same-old', retry_asset_requests=[rid])
    # Only a confirmed empty result may now use the original automatic allowance.
    env.images.cannot_retrieve = lambda local: local.startswith('adw-'+bid[:8])
    env.images.script = ['timeout', 'timeout']
    for n in range(2):
        assert wb.changed_continuous_runs() == [cid]
        wb._advance_continuous(cid)
        now += 31
        assert env.images.sent == 5+n
    assert wb.changed_continuous_runs() == []
    assert len(wb.batch_view(bid)['requests']) == 4 and not finished


def test_direct_receipt_pause_after_approval_and_resume_once(waiting, monkeypatch):
    """Use the actual local receipt reader. The replacement goes to the current fake route."""
    import json
    from workbench.apiimages import OpenAIImageAPIProvider
    env, eid, cid, adopted, finished = waiting
    wb = env.wb
    direct = OpenAIImageAPIProvider(wb.store.root / 'image-api')
    wb.image_providers_map[direct.name] = direct
    monkeypatch.setattr(direct, 'submit', lambda _: pytest.fail('must not resubmit to the previous route'))
    bid = wb._continuous_record(cid)['cursor']['images']['chair']['pendingBatch']
    old, = wb.batch_view(bid)['requests']
    job = direct.root / old['local_request_id']
    job.mkdir(parents=True)
    receipt = dict(state='unknown', error='API 连接中断或超时，请核对原请求', providerRequestId=None)
    (job/'receipt.json').write_text(json.dumps(receipt))
    with env.db() as db:
        db.execute('UPDATE image_request SET route=?,error=? WHERE id=?',
                   (json.dumps(dict(provider=direct.name)), receipt['error'], old['id']))
    assert targets(wb, eid)['chair'] == old['id']
    advance = wb._advance_continuous
    def pause_before_dispatch(current):
        wb.pause_continuous(current)
        return advance(current)
    with monkeypatch.context() as m:
        m.setattr(wb, '_advance_continuous', pause_before_dispatch)
        wb.resume_continuous(cid, 'approve', retry_asset_requests=[old['id']])
    assert wb._continuous_record(cid)['state'] == 'paused'
    assert wb.changed_continuous_runs() == [] and env.images.sent == 3
    queued = wb.batch_view(bid)['requests'][-1]
    assert queued['state'] == 'pending' and queued['submitted_at'] is None
    wb.resume_continuous(cid, 'resume')
    original, retry = wb.batch_view(bid)['requests']
    assert env.images.sent == 4 and not finished
    assert retry['id'] == queued['id'] and retry['provider'] == env.images.name
    assert original['state'] == 'unknown' and retry['state'] == 'succeeded'
    assert wb._need(eid, 'chair')['adopted_version_id'] == retry['asset_version_id']
    assert wb._need(eid, 'ball')['adopted_version_id'] == adopted
    assert set(targets(wb, eid)) == {'bucket'}
    assert json.loads((job/'receipt.json').read_text()) == receipt
