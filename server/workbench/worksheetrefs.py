"""Choose adopted artwork for the shots that will actually use it."""
from collections import defaultdict
import json

from . import imagechoices, referenceops, timeline
from .db import connect
from .worksheet import CATEGORIES, board_source_rows, locked_board_scenes


SELECTION = '采用素材逐段选图'


def legacy_selection_matches(wb, cid, eid, receipt, inputs):
    """Verify an old receipt, whose hash included the rule text but no image versions."""
    from .continuous_judgments import fingerprint

    versions = inputs['materials'].get('candidateVersions')
    run_id = receipt.get('runId')
    if not run_id and receipt.get('decisionSource') == 'local_fallback' and receipt.get('attempts'):
        attempt = receipt['attempts'][0]
        run_id = attempt.get('actualRunId') or attempt.get('runId')
    if not versions or not run_id:
        return False
    with connect(wb.db_path) as db:
        run = db.execute(
            "SELECT r.manifest_relpath,r.created_at FROM run r JOIN task t ON t.id=r.task_id "
            "WHERE r.id=? AND t.episode_id=? AND r.status='succeeded'", (run_id, eid)
        ).fetchone()
        if not run:
            return False
        needs = {r['need_key']: r for r in db.execute(
            'SELECT need_key,adopted_version_id,updated_at FROM asset_need WHERE episode_id=? AND removed=0', (eid,)
        )}
        locks = locked_board_scenes(db, eid)
        for key, vid in versions.items():
            need = needs.get(key)
            if need and need['adopted_version_id'] == vid and need['updated_at'] <= run['created_at']:
                continue
            # A legacy 08 repair may have overwritten the card since selection.
            # Confirm the locked 07 source had already been adopted at that time.
            if locks.get(key) != vid or not db.execute(
                "SELECT 1 FROM command WHERE command_id=? AND kind='adopt_asset_needs' AND created_at<=?",
                (f'{cid}:repair-adopt:{key}:{vid}', run['created_at'])
            ).fetchone():
                return False
    try:
        manifest, _ = wb.store.load_manifest(run['manifest_relpath'])
        if manifest.get('judgmentKind') != SELECTION:
            return False
        old_rules = next((e for e in manifest['inputs'] if e['role'] == 'expert_rules'), None)
        facts = inputs['expertRules']
        if old_rules:
            saved = json.loads(wb.store.read_blob(old_rules['sha256']))
            facts = {**facts, 'rule': saved['rule'], 'ruleRevision': saved['ruleRevision']}
        material = {k: v for k, v in inputs['materials'].items() if k != 'candidateVersions'}
        return fingerprint(dict(inputs, expertRules=facts, materials=material)) == receipt['basisHash']
    except (OSError, ValueError, TypeError, KeyError):
        return False


def fallback_shots(candidates, shots):
    """Prefer literal IDs. Accept separators and type prefixes only for unique aliases."""
    def alias(key):
        parts=key.casefold().replace('-', '_').split('_')
        return '_'.join(parts[1:] if parts[0] in ('prop','state','scene','costume') else parts)

    by_key={c['key']:c for c in candidates}
    normalized=defaultdict(list)
    aliases=defaultdict(list)
    for key in by_key:
        normalized[key.casefold().replace('-', '_')].append(key)
        aliases[alias(key)].append(key)
    matched=defaultdict(list)
    for shot in shots:
        for prop in shot.get('propStates') or {}:
            full=prop.casefold().replace('-', '_')
            keys=[prop] if prop in by_key else normalized.get(full,[])
            if not keys and alias(prop)==full:
                keys=aliases.get(full,[])
            if len(keys)==1 and shot['id'] in by_key[keys[0]]['shots'] and shot['id'] not in matched[keys[0]]:
                matched[keys[0]].append(shot['id'])
    return [dict(key=key,shots=matched[key]) for key in by_key if key in matched]


def exact_selection(segments):
    """Return only unambiguous identifier matches that all fit in their segment."""
    result = {}
    for seg in segments:
        picks = fallback_shots(seg['candidates'], seg['shots'])
        if not picks or len(picks) > seg['limit']:
            return {}
        result[seg['segment']] = picks
    return dict(segments=result)


def owned(rule):
    return (rule.get('selectedBy') == 'agent'
            and set(rule.get('autoBindings', {})) == {'worksheet'}
            and not any(rule.get('bindingBase', {}).values()))


def selection_problems(segments, answer):
    rows = answer.get('segments') if isinstance(answer, dict) else None
    if not isinstance(rows, dict) or set(rows) != {s['segment'] for s in segments}:
        return ['按给出的段号逐段返回选择，可为空数组']
    for seg in segments:
        picks = rows[seg['segment']]
        allowed = {c['key']: c['shots'] for c in seg['candidates']}
        if not isinstance(picks, list) or len(picks) > seg['limit']:
            return ['选图数量超过本段可用名额']
        seen = set()
        for pick in picks:
            if not isinstance(pick, dict):
                return ['逐项填写素材编号与镜号']
            key, ids = pick.get('key'), pick.get('shots')
            if not isinstance(key, str) or key in seen or key not in allowed:
                return ['只选择本段的不重复候选编号']
            if not isinstance(ids, list) or not ids or any(i not in allowed[key] for i in ids):
                return ['选中的图须对应实际使用的候选镜头']
            seen.add(key)
    return []


def _selection_material(wb, manifest_path):
    try:
        manifest, _ = wb.store.load_manifest(manifest_path)
        if manifest.get('judgmentKind') != '采用素材逐段选图':
            return None
        entry = next(e for e in manifest['inputs'] if e['role'] == 'judgment_materials')
        material = json.loads(wb.store.read_blob(entry['sha256']))
    except (OSError, ValueError, StopIteration):
        return None
    return material


def retained_selection(wb, cid, eid, plan_id, current):
    """Carry a completed selection through an exact, already-approved image replacement."""
    replacements = wb._continuous_record(cid)['cursor'].get('reviewReplacements', {})
    if not replacements or not current['referenceDecisions']:
        return None
    prefix = f'{cid}:judgment:采用素材逐段选图:{plan_id}:'
    with connect(wb.db_path) as db:
        history = db.execute(
            "SELECT r.id,r.manifest_relpath FROM command c JOIN run r ON r.id=json_extract(c.result,'$.runId') "
            "WHERE c.kind='create_task' AND c.command_id LIKE ? AND r.status='succeeded' ORDER BY r.created_at DESC",
            (prefix + '%',),
        ).fetchall()
        adopted = dict(db.execute('SELECT need_key,adopted_version_id FROM asset_need WHERE episode_id=? AND removed=0 AND adopted_version_id IS NOT NULL', (eid,)))
        adopted_keys = {vid: k for k, vid in adopted.items()}
        current_versions = current.get('candidateVersions')
        if current_versions is None:
            current_versions = {**adopted, **locked_board_scenes(db, eid)}
    for run in history:
        prior = _selection_material(wb, run['manifest_relpath'])
        if not prior:
            continue
        old_ops = prior['referenceDecisions']
        new_ops = current['referenceDecisions']
        if (old_ops == new_ops or new_ops[:len(old_ops)] != old_ops or
                prior['staleReferenceDecisions'] != current['staleReferenceDecisions']):
            continue
        covered = defaultdict(set)
        for op in new_ops[len(old_ops):]:
            target = op.get('to')
            if op['action'] != 'replace' or replacements.get(op.get('from')) != target or target not in adopted_keys:
                break
            covered[adopted_keys[target]].update(op['shots'])
        else:
            try:
                result = json.loads((wb.store.run_dir(run['id']) / 'result.json').read_bytes())
                answer = json.loads(result['reply'])
            except (OSError, ValueError, TypeError, KeyError):
                continue
            if selection_problems(prior['segments'], answer):
                continue
            original = answer['segments']
            old_segments = {s['segment']: s for s in prior['segments']}
            current_ids = {s['segment'] for s in current['segments']}
            if not current_ids <= old_segments.keys():
                continue
            # A fully replaced segment has no candidates left and is omitted by
            # select(). Its disappearance must not invalidate unchanged peers.
            # Only an explicit replacement covering all its candidates qualifies.
            omitted = old_segments.keys() - current_ids
            if any(not set(c['shots']) <= covered.get(c['key'], set())
                   for sid in omitted for c in old_segments[sid]['candidates']):
                continue
            retained = {}
            for seg in current['segments']:
                sid = seg['segment']
                before = old_segments[sid]
                remaining = {c['key'] for c in seg['candidates']}
                old_versions = prior.get('candidateVersions', {})
                if old_versions and any(old_versions.get(k) != current_versions.get(k) for k in remaining):
                    break
                removed = {c['key'] for c in before['candidates']} - remaining
                if (not removed <= covered.keys() or before['limit'] - seg['limit'] != len(removed) or
                        dict(before, limit=seg['limit'], candidates=[c for c in before['candidates'] if c['key'] in remaining]) != seg):
                    break
                picks = original[sid]
                if any(p['key'] in removed and not set(p['shots']) <= covered[p['key']] for p in picks):
                    break
                retained[sid] = [p for p in picks if p['key'] in remaining]
            else:
                answer = dict(segments=retained)
                if not selection_problems(current['segments'], answer):
                    return answer, run['id']
    return None


def redundant_interrupted_selection(wb, cid, eid, cursor, run):
    if not cursor.get('reviewReplacements'):
        return False
    prefix = '采用素材逐段选图:'
    plan_id = next((key[len(prefix):] for key, receipt in cursor.get('judgmentReceipts', {}).items()
                    if key.startswith(prefix) and any(a['runId'] == run['id'] for a in receipt['attempts'])), None)
    if not plan_id:
        return False
    material = _selection_material(wb, run['manifest_relpath'])
    return bool(material and retained_selection(wb, cid, eid, plan_id, material))


def select(wb, cid, eid, plan_id, plan, matrix, *, selected_segments=None):
    from .continuous_judgments import compact_shots, fingerprint

    shots = compact_shots(plan)
    needs = [n for n in board_source_rows(wb,eid)
             if n.get('adopted_version_id') and n['decision'] != 'text_only'
             and CATEGORIES.get(n['kind']) in ('scene', 'prop', 'state', 'costume')]
    with connect(wb.db_path) as db:
        rules = {r['versionId']: r for r in imagechoices.requirements(db, eid)}
        operations,stale=referenceops.decisions(db,eid,plan)
        products={r[0] for r in db.execute('SELECT version_id FROM episode_product WHERE episode_id=?',(eid,))}
        unchanged=referenceops.unchanged_segments(db,eid,plan)
    old = {vid: rule for vid, rule in rules.items() if 'worksheet' in rule.get('autoBindings', {})}
    by_shot = {s['id']: s for s in plan.get('shots', [])}
    adopted_vids = {n['adopted_version_id'] for n in needs}
    drifted_segments = set()
    for vid, rule in old.items():
        shot_basis = rule.get('shotBasis') if isinstance(rule.get('shotBasis'), dict) else {}
        for sid in rule.get('shotIds', []):
            sh = by_shot.get(sid)
            if not sh:
                continue
            if vid not in adopted_vids or (sid in shot_basis and timeline.shot_fingerprint(sh) != shot_basis[sid]):
                drifted_segments.add(sh['segment'])
    unchanged = unchanged - drifted_segments
    if selected_segments is not None:
        unchanged.update(s['id'] for s in plan['segments'] if s['id'] not in selected_segments)
    fixed = [r for r in rules.values() if not owned(r)]
    segments = []
    by_key = {n['need_key']: n for n in needs}
    cast = {r['segment']: r['cells'] for r in matrix['rows']}
    cursor = wb._continuous_record(cid)['cursor']
    drawings = cursor.get('productDrawings', {})
    for seg in plan['segments']:
        sid = seg['id']
        if selected_segments is not None and sid not in selected_segments:continue
        group = [s for s in shots if s['segment'] == sid]
        shot_ids = {s['id'] for s in group}
        if sid in unchanged and seg['strategy']!='grid':continue
        if seg['strategy'] == 'grid':
            # A resumed grid already occupies the cast cells. Count the original
            # artwork that goes into the drawing, not the resulting board.
            artwork = cursor.get('gridArtwork', {}).get(sid, {})
            reserved = {d['master'] for d in drawings.get(sid, [])}
            for role in {role for shot in group for role in shot.get('visibleRoles', [])}:
                vid = cast.get(sid, {}).get(role, {}).get('assetVersionId')
                if vid and vid == artwork.get('versionId'):
                    vid = artwork.get('roleInputs', {}).get(role) or matrix['roster'].get(role, {}).get('assetVersionId')
                if vid:
                    reserved.add(vid)
        else:
            reserved = {c['assetVersionId'] for c in cast.get(sid, {}).values()
                        if c.get('status') == 'ok' and c.get('assetVersionId')}
            reserved.update(s[k] for s in plan['shots'] if s['segment'] == sid
                            for k in ('startAssetId', 'endAssetId') if s.get(k))
            for rule in fixed:
                sources = rule.get('autoBindings', {})
                scopes = ([rule.get('bindingBase', {})] + [v for k, v in sources.items() if k != 'worksheet']
                          if 'worksheet' in sources else [rule])
                if any(sid in scope.get('targetSegments', []) or shot_ids.intersection(scope.get('shotIds', []))
                       for scope in scopes):
                    reserved.add(rule['versionId'])
        candidates = []
        for n in needs:
            vid = n['adopted_version_id']
            rule = rules.get(vid)
            shareable = (not rule or rule.get('selectedBy') == 'agent'
                         and not any(rule.get('bindingBase', {}).values())
                         and set(rule.get('autoBindings', {})) <= {'scene', 'worksheet'}
                         and (bool(rule.get('autoBindings')) or bool(rule.get('effectiveScope'))))
            if vid in reserved or (seg['strategy'] != 'grid' and not shareable):
                continue
            if vid in products and any(k.startswith('product:') for k in (rule or {}).get('autoBindings',{})):
                continue
            eligible = [s['id'] for s in group
                        if (not n['scene_ids'] or s.get('origin', {}).get('scene') in n['scene_ids'])
                        and (CATEGORIES.get(n['kind']) not in ('identity', 'state', 'costume')
                             or not n.get('role_id') or 'visibleRoles' not in s or n['role_id'] in s['visibleRoles'])]
            eligible=referenceops.permitted(operations,vid,eligible)
            if eligible:
                candidates.append(dict(key=n['need_key'], title=n['title'], detail=n['description'],
                                       kind=n['kind'], shots=eligible))
        limit = (16 if seg['strategy'] == 'grid' else 9) - len(reserved)
        if candidates and limit > 0:
            segments.append(dict(segment=sid, strategy=seg['strategy'], referenceUse=seg.get('referenceUse'),
                                 shots=group, candidates=candidates, limit=limit))

    def validate(answer):
        return selection_problems(segments, answer)

    flex = defaultdict(list)
    need_keys = {}
    grid = defaultdict(list)
    for vid,rule in old.items():
        if vid not in adopted_vids:continue
        kept=[s['id'] for s in shots if s['segment'] in unchanged and s['id'] in rule['shotIds']]
        if kept:flex[vid].extend(kept)
    if segments:
        instruction = ('按定稿分镜选本段实际需要的参考图。优先维持主场景、角色装束、关键道具及其正确状态。'
                       '同一物件的不同状态只选对应镜头。通用道具可不选；不必凑数。flex 用于视频，grid 用于画九宫格。'
                       '只读条目与分镜，无须评图。reply {"segments":{"段号":[{"key":"素材编号","shots":["镜号"]}]}}。')
        versions = {c['key']: by_key[c['key']]['adopted_version_id'] for s in segments for c in s['candidates']}
        material = dict(segments=segments, referenceDecisions=operations, staleReferenceDecisions=stale,
                        candidateVersions=versions)
        prior = retained_selection(wb, cid, eid, plan_id, material)
        if prior:
            answer, source_run = prior
            basis = fingerprint([plan_id, source_run, material])
        else:
            answer, basis = wb._continuous_bounded_json(cid, SELECTION, plan_id, instruction,
                                                         material, validate, fallback=lambda:exact_selection(segments))
        for seg in segments:
            for pick in answer['segments'][seg['segment']]:
                key = pick['key']
                if seg['strategy'] == 'grid':
                    grid[seg['segment']].append(by_key[key]['adopted_version_id'])
                else:
                    vid = by_key[key]['adopted_version_id']
                    need_keys[vid] = key
                    flex[vid].extend(pick['shots'])
        for vid, ids in flex.items():
            deduped = list(dict.fromkeys(ids))
            if vid not in need_keys:
                old_rule = old.get(vid)
                old_ids = list(dict.fromkeys((old_rule or {}).get('autoBindings', {}).get('worksheet', {}).get('shotIds', [])))
                if not old_rule or set(deduped) == set(old_ids):
                    continue
                key = (old_rule.get('autoBindings', {}).get('worksheet', {}).get('needKey')
                       or next((n['need_key'] for n in needs if n['adopted_version_id'] == vid), None))
                title = by_key[key]['title'] if key in by_key else old_rule.get('name', '参考图')
                wb._continuous_bind(cid, vid, deduped, plan_id, 'worksheet', fingerprint([plan_id, deduped]),
                                    '按分镜选用：' + title, rules.get(vid), need_key=key)
                continue
            key = need_keys[vid]
            wb._continuous_bind(cid, vid, deduped, plan_id, 'worksheet', basis,
                                '按分镜选用：' + by_key[key]['title'], rules.get(vid), need_key=key)
    for vid, rule in old.items():
        if vid not in flex:
            wb.bind_required_image(eid, vid, [], plan_id, 'worksheet', fingerprint(rule),
                                   '当前分镜已不使用该素材', rule)
    return grid
