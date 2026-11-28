"""Resolve a prompt scaffold's binding findings before retrying the same operation."""
import json

from . import deliverybindings, imagechoices, promptbasis, promptdraft, referenceops, workflow
from .db import connect, dumps, transaction
from .errors import Conflict, PromptBindingRequired


def check_current(wb, cid, eid):
    try:
        scaffold = promptdraft.draft(wb,eid,bindings_only=True)
    except PromptBindingRequired as exc:
        return repair_scaffold(wb,cid,eid,exc)
    plan_id = wb._continuous_art(eid,'plan')['adopted_version_id']
    deliverybindings.repair(wb,cid,eid,dict(kind='binding_acceptance',planVersionId=plan_id))
    return scaffold


def repair_known_targets(wb, cid, eid, vid):
    """Resolve identifiable board changes before ordinary artwork selection refreshes the scope."""
    plan = wb._continuous_version(vid)
    acceptance = dict(kind='binding_acceptance',planVersionId=vid)
    with connect(wb.db_path) as db:
        edited=db.execute("SELECT 1 FROM ai_decision WHERE ref=? AND reverted_at IS NULL "
                          "AND json_extract(detail,'$.recordKind')='reference_edit' LIMIT 1",(vid,)).fetchone()
    order=wb._continuous_record(cid)['cursor'].get('nextRepair')
    pending_order=order if order and order['stage']=='prompts' else None
    if edited:deliverybindings.repair(wb,cid,eid,acceptance)
    seen = set()
    strategies = {s['id']:s['strategy']=='grid' for s in plan['segments']}
    while True:
        with connect(wb.db_path) as db:
            rules = imagechoices.requirements(db,eid,plan)
            if not rules:break
            grids = dict(db.execute('SELECT id,grid FROM asset_version WHERE id IN (SELECT value FROM json_each(?))',
                                    (dumps([r['versionId'] for r in rules]),)))
        _,issues = imagechoices.check_scope(rules,plan,'full',strategies,{})
        issue = next((i for i in issues if i['kind'] in ('binding_drift','binding_target_missing')),None)
        if not issue:
            issue = next((imagechoices.strategy_finding(r,s) for r in rules for s in r['targetSegments']
                          if s in strategies and strategies[s]!=bool(grids[r['versionId']])),None)
        if not issue:break
        if pending_order:
            wb._continuous_cursor(cid,promptBindingRecovery=dict(plan=vid,order=pending_order))
        _repair_issue(wb,cid,eid,vid,plan,issue,seen)
        deliverybindings.repair(wb,cid,eid,acceptance)
    if seen and pending_order:wb._continuous_cursor(cid,promptBindingRecovery=None)


def _repair_issue(wb,cid,eid,vid,plan,issue,seen):
    wb._continuous_checkpoint(cid)
    marker = referenceops.fingerprint([vid,issue])
    if marker in seen:
        raise Conflict('引用操作后仍未落实到当前镜头：'+issue['file'])
    seen.add(marker)
    if wb._continuous_art(eid,'plan')['adopted_version_id'] != vid:
        raise Conflict('分镜版本已变化，按当前版本重新准备提示词')
    with connect(wb.db_path) as db:
        rule = next((r for r in imagechoices.requirements(db,eid,plan) if r['versionId']==issue['versionId']), None)
    if not rule:return
    if issue['kind'] == 'binding_drift':
        shots = [s for s in plan['shots'] if s['segment'] in issue['affectedSegments']]
        deliverybindings.repair_required_image(wb,cid,eid,vid,plan,shots,issue,judgment='提示词必用图绑定核对')
    else:
        _resolve_target(wb,cid,eid,vid,plan,issue,rule)


def repair_scaffold(wb, cid, eid, error):
    """Run outside the transaction that attempted to freeze a prompt request."""
    seen = set()
    while True:
        vid = error.plan_version
        plan = wb._continuous_version(vid)
        issue = error.detail[0]
        _repair_issue(wb,cid,eid,vid,plan,issue,seen)
        if not workflow.binding_candidate.get():
            deliverybindings.repair(wb,cid,eid,dict(kind='binding_acceptance',planVersionId=vid))
        try:
            return promptdraft.draft(wb, eid, bindings_only=True)
        except PromptBindingRequired as remaining:
            error = remaining


def _resolve_target(wb, cid, eid, vid, plan, issue, rule):
    image = rule['versionId']
    strategy = {s['id']: s.get('strategy')=='grid' for s in plan['segments']}
    scope = set(issue['affectedSegments'])
    if issue['kind'] == 'binding_target_missing':
        # Existing targets on other shots remain valid. Locate a removed shot from its last board.
        missing = set(issue['shotIds'])
        scope = set()
        with connect(wb.db_path) as db:
            for row in db.execute("SELECT content FROM version WHERE artifact_id=(SELECT artifact_id FROM version WHERE id=?) "
                                  "AND display_no<(SELECT display_no FROM version WHERE id=?) ORDER BY display_no DESC", (vid,vid)):
                if not missing:break
                for shot in json.loads(row[0]).get('shots',[]):
                    if shot['id'] in missing:
                        missing.remove(shot['id'])
                        if shot['segment'] in strategy:scope.add(shot['segment'])
    director = rule.get('selectedBy')=='user'
    required = set(rule.get('bindingBase',rule).get('targetSegments',[])) & strategy.keys() if director else set()
    scope = scope or required or set(strategy)
    scoped = [s['id'] for s in plan['shots'] if s['segment'] in scope]
    grid = bool(wb.asset_version(image)['grid'])
    candidates = [s['id'] for s in plan['shots'] if s['segment'] in scope and strategy[s['segment']]==grid]
    with connect(wb.db_path) as db:
        ops,_ = referenceops.decisions(db,eid,plan)
        basis = referenceops.binding_basis(db,eid,plan,scope)
    item = dict(versionId=image, file=rule['name'], reason=rule['reason'], limitations=rule['limitations'],
                problem=issue, scopeShotIds=scoped, candidateShotIds=referenceops.permitted(ops,image,candidates),
                directorRequired=director, requiredSegments=sorted(required & scope))
    if issue['kind']=='binding_target_missing':
        retained = set(referenceops.scope_shots(rule,plan))
        item['dropShotIds'] = [s for s in scoped if s not in retained]
    wb._resolve_unmatched_required_images(cid,eid,vid,plan,[item],binding_basis=basis)


def sync_shot_scopes(wb, cid, eid, vid, gaps):
    """If only shot assignments changed, keep the writer's exact prose and image labels."""
    with connect(wb.db_path) as db:
        plan_id=db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='plan'",(eid,)).fetchone()[0]
        plan = wb._adopted_content(db,eid,'plan')
        ops,_ = referenceops.decisions(db,eid,plan)
        if not ops:return vid,set(gaps)
        basis = referenceops.binding_basis(db,eid,plan,gaps)
    try:
        scaffold = promptdraft.draft(wb,eid,bindings_only=True)
    except PromptBindingRequired as exc:
        repair_scaffold(wb,cid,eid,exc)
        fresh = wb._continuous_reference_gaps(eid,wb._continuous_version(vid))
        return sync_shot_scopes(wb,cid,eid,vid,{s:fresh[s] for s in gaps if s in fresh})
    content = wb._continuous_version(vid)
    updated = set()
    for sid,issues in gaps.items():
        entry = content['segments'].get(sid)
        if not entry or sid not in scaffold['segments']:continue
        current = scaffold['segments'][sid]['refs']
        old = [ref for ref in entry['refs'] if ref.get('kind')=='image']
        if [(r['assetVersionId'],r['label']) for r in old] != [(r['assetVersionId'],r['label']) for r in current]:
            continue
        wanted = {i['versionId'] for i in issues}
        changed = {r['assetVersionId']:r['shots'] for prev,r in zip(old,current)
                   if r['assetVersionId'] in wanted and r.get('shots') and prev.get('shots')!=r['shots']}
        if not changed or changed.keys()!=wanted:continue
        for ref in old:
            if ref['assetVersionId'] in changed:
                ref['shots'] = changed[ref['assetVersionId']]
                ref.pop('visualReviewId',None)
        for use in entry.get('materialUses',[]):
            if use['assetVersionId'] in changed:use['shots']=changed[use['assetVersionId']]
        updated.add(sid)
    if not updated:return vid,set(gaps)
    wb._continuous_checkpoint(cid)
    with transaction(wb.db_path) as db:
        run=db.execute("SELECT state,pause_requested,cursor FROM continuous_run WHERE id=?",(cid,)).fetchone()
        cursor=json.loads(run['cursor'])
        live=wb._adopted_content(db,eid,'plan')
        current_plan=db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='plan'",(eid,)).fetchone()[0]
        if (current_plan!=plan_id or run['state']!='running' or run['pause_requested'] or cursor.get('pendingUserChange')
                or cursor.get('promptCandidate')!=vid or referenceops.binding_basis(db,eid,live,gaps)!=basis):
            raise Conflict('提示词底稿或绑定已变化，按当前版本同步')
        aid=db.execute("SELECT artifact_id FROM version WHERE id=?",(vid,)).fetchone()[0]
        new=wb._new_version(db,aid,vid,'manual',content,note='同步专家已确认的镜头引用范围',baseline_from=vid,same_edition=True)
        # Binding maintenance alone does not certify prose against a changed storyboard.
        promptbasis.record(db,new,vid,content,live,restored_from=vid)
        cursor['ownedVersions']=list(dict.fromkeys([*cursor.get('ownedVersions',[]),new]))
        cursor['promptCandidate']=new
        db.execute('UPDATE continuous_run SET cursor=? WHERE id=?',(dumps(cursor),cid))
    return new,set(gaps)-updated
