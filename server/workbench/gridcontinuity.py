"""Continue recorded storyboard decisions across production runs, retaining image bytes."""
import json

from . import imagechoices
from .db import connect
from .storage import canonical, sha256_bytes


def active_source(rule, source):
    binding = rule.get('autoBindings', {}).get(source)
    return binding is not None and not binding.get('inactive')


def restore(wb, cid, eid):
    current = wb._continuous_record(cid)
    cursor = current['cursor']
    owned = dict(cursor.get('gridArtwork', {}))
    replacements = dict(cursor.get('reviewReplacements', {}))
    with connect(wb.db_path) as db:
        rules = {r['versionId']: r for r in imagechoices.requirements(db, eid)}
        history = db.execute('SELECT id,cursor FROM continuous_run WHERE episode_id=? AND id<>? '
                             'AND created_at<=? ORDER BY created_at DESC,rowid DESC',
                             (eid, cid, current['created_at'])).fetchall()
    inherited = []
    for record in history:
        previous = json.loads(record['cursor'])
        for sid, artwork in previous.get('gridArtwork', {}).items():
            if sid in owned:
                continue
            rule = rules.get(artwork.get('versionId'), {})
            # A director may have explicitly released this board since the run.
            if not active_source(rule, 'grid:' + sid):
                continue
            owned[sid] = artwork
            for old, new in previous.get('reviewReplacements', {}).items():
                replacements.setdefault(old, new)
            inherited.append(dict(segment=sid, versionId=artwork['versionId'], sourceRun=record['id']))
    if inherited:
        wb._continuous_cursor(cid, gridArtwork=owned, reviewReplacements=replacements)
        for item in inherited:
            wb._continuous_log(cid, 'plan', 'choose_image', item['versionId'],
                               '接续上一轮已选九宫格，按当前分镜核对后复用', item)
    return owned


def reconcile(wb, cid, eid, plan_id, owned, segments=None):
    """Release superseded AI contributions, including those left by older runs."""
    plan = wb._continuous_version(plan_id)
    selected = {s['id']: owned[s['id']]['versionId'] for s in plan['segments']
                if s['strategy'] == 'grid' and s['id'] in owned and (segments is None or s['id'] in segments)}
    with connect(wb.db_path) as db:
        rules = imagechoices.requirements(db, eid)
    by_version = {r['versionId']: r for r in rules}
    # Persist the scope before removing the very bindings that identify the conflict.
    repair = wb._continuous_record(cid)['cursor'].get('nextRepair') or {}
    if (repair.get('stage') == 'prompts' and not repair.get('segments')
            and repair.get('reason') == '图片绑定冲突'):
        conflicts = [sid for sid, chosen in selected.items()
                     if any(r['versionId'] != chosen and active_source(r, 'grid:' + sid) for r in rules)]
        if conflicts:
            wb._continuous_cursor(cid, nextRepair=dict(repair, segments=conflicts))
    for segment in wb.cast_matrix(eid)['rows']:
        sid = segment['segment']
        chosen = selected.get(sid)
        if not chosen:
            continue
        for role, cell in segment['cells'].items():
            previous = cell.get('assetVersionId')
            rule = by_version.get(previous, {})
            if (cell.get('status') == 'ok' and previous != chosen
                    and active_source(rule, 'grid:' + sid)):
                wb.set_cast(eid, sid, role, 'ok', chosen, opening_confirmed=True,
                            note='接续本段已选九宫格', command_id=f'{cid}:reconcile-grid-cast:{sid}:{role}:{previous}:{chosen}')
    for rule in rules:
        for source in rule.get('autoBindings', {}):
            if not source.startswith('grid:') or not active_source(rule, source):
                continue
            sid = source[5:]
            if segments is not None and sid not in segments:
                continue
            if selected.get(sid) == rule['versionId']:
                continue
            expected = wb._continuous_image_rule(eid, rule['versionId'])
            if not active_source(expected or {}, source):
                continue
            basis = sha256_bytes(canonical([plan_id, source, selected.get(sid), expected]))
            wb.bind_required_image(eid, rule['versionId'], [], plan_id, source, basis,
                                   '接续当前九宫格，撤回旧图的系统绑定', expected,
                                   command_id=f'{cid}:release-grid:{basis}')
            wb._continuous_log(cid, 'plan', 'choose_image', selected.get(sid) or rule['versionId'],
                               '已撤回旧九宫格的系统必用范围，图片保留',
                               dict(segment=sid, previousVersionId=rule['versionId'], versionId=selected.get(sid)))
