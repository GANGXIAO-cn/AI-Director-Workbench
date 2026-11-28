"""Resolve delivery reference findings on the adopted board and its actual images."""
from . import imagechoices, referenceops, revisionreview, workflow
from .db import connect
from .errors import Conflict


KINDS = {'grid_binding_drift', 'binding_drift', 'binding_acceptance'}


def repair(wb, cid, eid, problem):
    wb._continuous_checkpoint(cid)
    art = wb._continuous_art(eid, 'plan')
    vid = art['adopted_version_id']
    if vid != problem['planVersionId']:
        return  # The next delivery check reads the new board.
    version = next(v for v in art['versions'] if v['id'] == vid)
    if problem['kind'] == 'binding_acceptance':
        gate = wb.adoption_gate(vid)
        if gate['bindingPending']:
            revision = revisionreview.prepare(wb, cid, 'plan', vid)
            if not (revision and revision[1].get('bindingExecution')) and not gate['review']:
                # An old adopted board can predate the first independent review.
                wb._continuous_submit_review(cid, vid, f'{cid}:adoption-review:{vid}')
                gate = wb.adoption_gate(vid)
                revision = revisionreview.prepare(wb, cid, 'plan', vid)
            if not revision or not revision[1].get('bindingExecution'):
                raise Conflict('引用修订执行记录缺少对应的局部验收依据')
            wb._stage_ruling(cid, 'plan', version, gate, revision)
        return

    plan = version['content']
    shots = [s for s in plan['shots'] if s['segment'] in problem['affectedSegments']]
    if problem['kind'] == 'grid_binding_drift':
        _grid_cell(wb, cid, eid, vid, plan, shots, problem)
    else:
        repair_required_image(wb, cid, eid, vid, plan, shots, problem)


def _grid_cell(wb, cid, eid, vid, plan, shots, problem):
    image, cell = problem['versionId'], problem['cell']
    binding = next((b for b in wb.grid_bindings(eid, image) if b['cell'] == cell), None)
    if not binding or binding['revision'] != problem['bindingRevision']:
        return
    durations = {s['id']: s['duration_ms'] for s in shots}
    rule = wb._continuous_image_rule(eid, image)
    material = dict(planVersion=vid, imageIds=[image], cell=cell, previousBinding=binding,
                    previousAction=problem['previousAction'], shots=shots,
                    requiredUse=rule, cellDescriptions=wb.asset_version(image).get('cells', []),
                    segments=[s for s in plan['segments'] if s['id'] in problem['affectedSegments']])

    def validate(answer):
        if not isinstance(answer, dict) or not isinstance(answer.get('reason'), str) or not answer['reason'].strip():
            return ['写明本格与当前镜头的对应依据']
        if answer.get('action') == 'unbind' and answer.get('shotId') is None and answer.get('offsetMs') is None:
            return []
        shot, offset = answer.get('shotId'), answer.get('offsetMs')
        if (answer.get('action') != 'bind' or not isinstance(shot, str) or shot not in durations
                or type(offset) is not int or not 0 <= offset <= durations[shot]):
            return ['只绑定本段已有镜头及其有效镜内毫秒位置，已无对应用途可解除本格']
        return []

    answer, basis = wb._continuous_bounded_json(
        cid, '交付九宫格格位核对', f'{vid}:{image}:{cell}',
        '结合本格实际图片、原用途、本段新镜头动作和采用分镜的格位设计，确定这一格当前对应的镜头。'
        '保留导演指定用途，只更新这一格的绑定。沿用或换绑时返回 {"action":"bind","shotId":"镜号","offsetMs":镜内整数毫秒,"reason":"依据"}。'
        '仅当原用途已经消失且没有对应镜头时可返回 {"action":"unbind","reason":"依据"}。', material, validate, stage='plan')
    wb._continuous_checkpoint(cid)
    target = answer.get('shotId')
    wb._set_grid_cell(eid, image, cell, binding['revision'], vid if target else None, target,
                      answer.get('offsetMs'), f'{cid}:delivery-grid:{basis}', expert_run=cid, checked_plan=vid,
                      decision=answer['reason'], required_use=rule)


def repair_required_image(wb, cid, eid, vid, plan, shots, problem, *, judgment='交付必用图绑定核对'):
    image = problem['versionId']
    with connect(wb.db_path) as db:
        rule = next((r for r in imagechoices.requirements(db, eid, plan) if r['versionId'] == image), None)
        if not rule:
            return
        drifted = imagechoices.drifted_shots(rule, {s['id']: s for s in shots}, problem['affectedSegments'])
        if set(drifted) != set(problem['shotIds']):
            return  # Delivery will rescan the current scope.
        basis = referenceops.binding_basis(db, eid, plan, problem['affectedSegments'])
        material, candidates = referenceops.material(wb, db, eid, plan, [s['id'] for s in shots])
    key = next((k for k, v in candidates.items() if v == image), None)
    if key is None:
        raise Conflict('必用图候选已变化，重新核对交付引用')
    drifted = set(drifted)
    material.update(reference=key, requiredUse=rule, driftedShots=sorted(drifted), shots=shots)

    def validate(answer):
        errors = referenceops.validate(answer, material)
        if errors:
            return errors
        ops = answer.get('referenceOps', [])
        if (not ops or answer.get('manuscriptChange') is not False
                or not isinstance(answer.get('reason'), str) or not answer['reason'].strip()):
            return ['请给出本图的引用操作与依据']
        covered = set()
        for op in ops:
            if (op.get('scope', 'shots') != 'shots' or key not in (op.get('from'), op.get('to'))
                    or (op.get('from') and (op['from'] != key or not set(op['shots']) <= drifted))):
                return ['只处理本图已报出的漂移，不解除其他图或无关镜头']
            covered.update(op['shots'])
        return [] if drifted <= covered else ['每个漂移镜头均须核对']

    answer, _ = wb._continuous_bounded_json(
        cid, judgment, f'{vid}:{image}', '只处理指定必用图在受影响镜头的绑定。'
        '仍适用则用 add 在原镜确认当前用途；换绑用 remove、add 或 replace。保留导演指定范围。'
        + referenceops.INSTRUCTION, material, validate, stage='plan')
    gate = wb.adoption_gate(vid)
    working = workflow.binding_candidate.get()
    base = working['base'] if working and working['episode']==eid else vid
    detail = dict(versionId=vid, decision='revise', review=gate['review'], acceptance=gate.get('revisionAcceptance'),
                  referenceOps=referenceops.resolve(answer, candidates, plan), manuscriptChange=False,
                  segments=problem['affectedSegments'], referencePlanBase=base, expectedBindingBasis=basis,
                  referenceBasis={s['id']: referenceops.shot_basis(s) for s in shots})
    order = referenceops.record_order(wb, cid, vid, answer['reason'], detail)
    referenceops.apply(wb, cid, vid, order)
