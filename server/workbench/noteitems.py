"""Lossless, local handling of version-bound reminder responsibilities."""
import json
from collections import Counter
from .storage import canonical

FIELD = 'productionNoteResponses'


def distinct(rows):
    """Collapse identical values only. A note identifier is not a row identifier."""
    result, seen = [], set()
    for row in rows:
        token = canonical(row)
        if token not in seen:
            result.append(row)
            seen.add(token)
    return result


def locations(row):
    return frozenset(v for v in (row.get('whereIds') or [row.get('where')]) if isinstance(v, str))


def target(rows, patch, scope, stage):
    """Find a unique edited item. Preserve every sibling on unresolved ambiguity."""
    candidates = [r for r in rows if isinstance(r, dict) and r.get('id') == patch['id']
                  and r.get('reportVersionId') in (None, patch.get('reportVersionId'))]
    if patch in candidates:
        return patch
    same = [r for r in candidates if r.get('owner') == patch.get('owner')]
    if patch.get('sceneIds'):
        scoped = [r for r in same if set(r.get('sceneIds') or []) == set(patch['sceneIds'])]
        if scoped:
            same = scoped
        elif same:
            return None
    named = locations(patch) | set(scope.get('whereIds') or []) | set(scope.get('obsoleteWhereIds') or [])
    if len(same) == 1:
        return same[0]
    if same:
        same_requirement = [r for r in same if r.get('reason') == patch.get('reason')
                            and locations(r) == locations(patch)]
        if len(same_requirement) == 1:
            return same_requirement[0]
        exact = [r for r in same if locations(r) == locations(patch)]
        if len(exact) == 1:
            return exact[0]
        intersect = [r for r in same if named & locations(r)]
        if len(intersect) == 1:
            return intersect[0]
    # A historical local order may replace a malformed owner or explicitly
    # retire an old location. It cannot silently retire a downstream handoff.
    if len(candidates) == 1 and not same:
        old = candidates[0]
        if old.get('owner') not in ('asset_design', 'plan', 'prompts', 'acting') or (
                old.get('owner') == stage and (locations(old) & named or scope.get('obsoleteWhereIds'))):
            return old
    return None


def update(rows, patch, scope, stage):
    rows = distinct(rows)
    old = target(rows, patch, scope, stage)
    if old is None:
        # Older source versions remain historical evidence, never the current answer.
        first = next((i for i,r in enumerate(rows) if isinstance(r,dict) and r.get('id')==patch['id']
                      and r.get('reportVersionId') != patch.get('reportVersionId')),len(rows))
        return rows[:first]+[patch]+rows[first:]
    return [patch if row is old else row for row in rows]


def _registration_parent(db, eid, vid):
    return db.execute("""SELECT v.base_id,b.content FROM version v JOIN artifact a ON a.id=v.artifact_id
        JOIN version b ON b.id=v.base_id AND b.artifact_id=v.artifact_id
        WHERE v.id=? AND a.episode_id=? AND a.stage='asset_design'
        AND v.origin='combined' AND v.note='按专家裁决登记制作提醒'""", (vid, eid)).fetchone()


def recover_design(db, eid, vid, doc, *, links):
    """Read through a provable historical all-matching-rows replacement.

    No history writes, no resurrection across a creative edit, a changed report
    or an unverified order. Only outstanding downstream assignments can return.
    """
    rows = doc.get(FIELD)
    if not isinstance(rows, list) or not rows:
        return doc
    unique = distinct(rows)
    if len(unique) == len(rows):
        return doc
    parent = _registration_parent(db, eid, vid)
    if not parent:
        return dict(doc, **{FIELD: unique})
    previous = json.loads(parent['content'])
    if {k:v for k,v in previous.items() if k != FIELD} != {k:v for k,v in doc.items() if k != FIELD}:
        return dict(doc, **{FIELD: unique})
    orders = [json.loads(r[0]) for r in db.execute("""SELECT detail FROM ai_decision WHERE episode_id=?
        AND ref=? AND stage='asset_design' AND kind='expert_judgment' AND reverted_at IS NULL""",
        (eid, parent['base_id']))]
    old_rows = previous.get(FIELD, [])
    counts = Counter(canonical(r) for r in rows)
    for patch in list(unique):
        if not isinstance(patch,dict) or counts[canonical(patch)] < 2 or patch.get('owner') != 'asset_design':
            continue
        key = patch.get('id')
        source = patch.get('reportVersionId')
        if not isinstance(source,str) or not isinstance(key,str) or key not in links.get(source, {}):
            continue
        old_group = [r for r in old_rows if isinstance(r,dict) and r.get('id')==key]
        if len(old_group) != counts[canonical(patch)] or not any(r.get('owner')=='asset_design' for r in old_group):
            continue
        edits = [edit for order in orders for edit in [order.get('localEdit'), *(order.get('reminderEdits') or [])]
                 if isinstance(edit,dict) and edit.get('field')==FIELD and edit.get('id')==key]
        if not edits or not all(edit.get('expectedResponse') and not edit.get('obsoleteWhereIds')
                                and all(patch.get(k)==v for k,v in edit['expectedResponse'].items()) for edit in edits):
            continue
        retained = [r for r in old_group if r.get('owner') in ('plan','prompts','acting')
                    and r.get('status')=='assigned' and r.get('reportVersionId')==source
                    and isinstance(r.get('reason'),str) and r['reason'].strip()]
        pos = unique.index(patch) + 1
        unique[pos:pos] = retained
    return dict(doc, **{FIELD:distinct(unique)})
