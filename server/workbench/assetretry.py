"""Director approval for individual unresolved 07 image orders, never for a whole episode."""
import json

from .errors import Conflict, row
from .expertrules import active_hold


def authorized(db, batch_id, replacement_id):
    # Use the persisted decision, not a client flag or the state of the original.
    return bool(db.execute("""SELECT 1 FROM ai_decision WHERE ref=? AND kind='regenerate_image'
        AND reverted_at IS NULL AND json_extract(detail,'$.directorAssetRetry') IS NOT NULL
        AND json_extract(detail,'$.replacementRequestId')=?""", (batch_id, replacement_id)).fetchone())


def unresolved(wb, batch, request):
    """Only an ended local call on an unqueryable route. Never override a live call."""
    if (request['state'] != 'unknown' or request['ended_at'] is None
            or request['asset_version_id'] or request['sha256']
            or request['error'] == '请核对原工作台的请求结果'):
        return False
    route = json.loads(request['route'] or '{}')
    provider = wb.image_providers_map.get(route.get('provider', batch['provider']))
    if not provider or getattr(provider, 'remote_status', True) or not hasattr(provider, 'in_flight'):
        return False
    rid = request['local_request_id']
    if provider.in_flight(rid):
        return False
    try:
        result = provider.inspect(rid)
    except (OSError, ValueError, KeyError):
        return False
    return result is None or (result.state == 'unknown' and not result.data)


def targets(wb, db, run, grace):
    if not run or run['state'] not in ('waiting_external', 'failed') or run['pause_requested']:
        return []
    cursor = run['cursor'] if isinstance(run['cursor'], dict) else json.loads(run['cursor'])
    if ((cursor.get('progressStage') or cursor.get('stage')) not in ('asset_design', 'assets')
            or cursor.get('stage') not in ('asset_design', 'assets')
            or any(cursor.get(k) for k in ('productHold', 'expertRuleHold', 'pendingUserChange', 'unknownExpertRequest'))):
        return []
    eid, cid = run['episode_id'], run['id']
    if active_hold(db, eid) or db.execute(
            'SELECT id FROM continuous_run WHERE episode_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1',
            (eid,)).fetchone()[0] != cid:
        return []
    available = []
    for block in cursor.get('blocks', []):
        if (block['kind'] != 'image_wait' or not block['scope'].startswith('need:')
                or len(block.get('batchIds', [])) != 1):
            continue
        key = block['scope'][5:]
        bid, = block['batchIds']
        batch = db.execute("""SELECT * FROM image_batch WHERE id=? AND episode_id=? AND count=1
            AND state='pending_reconcile' AND authorization IS NOT NULL""", (bid, eid)).fetchone()
        if not batch:
            continue
        command = json.loads(batch['authorization']).get('command')
        item = json.loads(batch['spec'])['items'][0]
        proof = item.get('imageProof') or {}
        if proof.get('cid') != cid or proof.get('key') != key or item['target'].get('grid'):
            continue
        need = db.execute('SELECT * FROM asset_need WHERE episode_id=? AND need_key=? AND removed=0',
                          (eid, key)).fetchone()
        if not need:
            continue
        if command == f'{cid}:authorize:{bid}':
            state = cursor.get('images', {}).get(key, {})
            if (state.get('pendingBatch') != bid or state.get('needRevision') != need['revision']
                    or need['adopted_version_id'] or not need['generation_requested']
                    or item['target'].get('needKey') != key):
                continue
        elif command == f'{cid}:repair-auth:{bid}':
            if not need['adopted_version_id'] or need['asset_id'] != item['target'].get('assetId'):
                continue
        else:
            continue
        req = db.execute('SELECT * FROM image_request WHERE batch_id=? ORDER BY ordinal DESC LIMIT 1',
                         (bid,)).fetchone()
        if (not req or req['ended_at'] is None or wb.clock() - req['ended_at'] < grace
                or not unresolved(wb, batch, req)):
            continue
        if run['state'] != 'failed' and wb._image_retry_confirmed(batch, req):
            continue  # already eligible for the automatic path
        available.append(dict(key=key, title=need['title'], requestId=req['id'], blockId=block['id']))
    return available


def selected(wb, db, cid, ids, grace):
    current = row(db, 'SELECT * FROM continuous_run WHERE id=?', cid)
    choices = {item['requestId']: item for item in targets(wb, db, current, grace)}
    if (not isinstance(ids, list) or not ids or any(not isinstance(i, str) or i not in choices for i in ids)
            or len(set(ids)) != len(ids)):
        raise Conflict('07 待补发图片已变化，请刷新后核对。未发送新请求。')
    return current, [choices[i] for i in ids]
