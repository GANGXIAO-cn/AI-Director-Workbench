"""Executable reminder decisions and bounded, source-backed evidence requests."""
import json

from . import productionnotes as pn


class NoteConflict(ValueError):
    def __init__(self, key, problems):
        super().__init__('；'.join(problems))
        self.key = key
        self.problems = problems


def response_errors(stage, key, response, content, basis):
    if not isinstance(response, dict) or response.get('id') != key:
        return ['record 须提供 response，含本条 id、owner、status、whereIds 和 reason']
    if set(response) - {'id', 'owner', 'status', 'whereIds', 'reason'}:
        return ['response 只填写 id、owner、status、whereIds、reason；内部来源由工作台关联']
    if not isinstance(response.get('reason'), str) or not response['reason'].strip():
        return ['登记须给出具体落实或转交依据']
    ids = response.get('whereIds')
    if not isinstance(ids, list) or any(not isinstance(i, str) or i not in pn.identifiers(stage, content) for i in ids):
        return ['登记 whereIds 须为当前稿的真实位置数组']
    item = dict(response, reportVersionId=basis['reportVersionId'])
    doc = dict(content, productionNoteResponses=[item])
    return [p['message'] for p in pn.coverage_status(stage, doc, basis)['problems'] if p['id'] == key]


def evidence_catalog(wb, db, eid, stage):
    """Expose real document entries, never infer that a requested report exists."""
    catalog, entries = [], {}
    for source in ('story', 'characters', 'world', 'treatment', 'script', 'asset_design'):
        if source == stage:
            continue
        row = db.execute('SELECT v.content,v.id FROM artifact a JOIN version v ON v.id=a.adopted_version_id '
                         'WHERE a.episode_id=? AND a.stage=?', (eid, source)).fetchone()
        if not row:
            key = source + ':missing'
            entries[key] = dict(status='missing', stage=source, reason='本阶段没有已采用稿')
            catalog.append(dict(key=key, stage=source, status='missing'))
            continue
        doc = json.loads(row['content'])
        for field, value in pn.model_value(doc).items():
            values = value if isinstance(value, list) else [value]
            for number, item in enumerate(values):
                key = f'{source}:{field}:{number}'
                label = (item.get('id') or item.get('sceneId') or item.get('title') or item.get('name')) if isinstance(item, dict) else None
                entries[key] = dict(status='provided', stage=source, field=field, content=item)
                catalog.append(dict(key=key, stage=source, field=field, label=label))
        for number, review in enumerate(db.execute(
                'SELECT id,scope,original_decision,observations FROM review WHERE version_id=? ORDER BY created_at DESC', (row['id'],))):
            key = f'{source}:review:{number}'
            issues = [dict(r) for r in db.execute('SELECT loc,category,reason,decision FROM issue WHERE review_id=?', (review['id'],))]
            entries[key] = dict(status='provided', stage=source, field='review',
                                content=dict(scope=review['scope'], decision=review['original_decision'], observations=review['observations'], issues=issues))
            catalog.append(dict(key=key, stage=source, field='review', label='已有审核记录'))
        for number, decision in enumerate(db.execute(
                "SELECT reason FROM ai_decision WHERE episode_id=? AND ref=? AND reverted_at IS NULL AND kind IN ('adopt','expert_judgment') ORDER BY created_at DESC", (eid, row['id']))):
            key = f'{source}:decision:{number}'
            entries[key] = dict(status='provided', stage=source, field='decision', content=decision['reason'])
            catalog.append(dict(key=key, stage=source, field='decision', label='已有专家决定'))
    return catalog, entries


def failed_registration(wb, run):
    """Classify only saved local reminder replies, including pre-fix receipts."""
    from .db import connect
    stage = run['task_stage']
    if stage not in ('asset_design', 'plan'):
        return None
    manifest, _ = wb.store.load_manifest(run['manifest_relpath'])
    scope = manifest.get('localEdit') or {}
    if scope.get('field') != 'productionNoteResponses':
        return None
    path = wb.store.run_dir(run['id'])/'failed-result.json'
    if not path.is_file():
        return None
    try:
        result = json.loads(path.read_bytes())
        change = next(c for c in result.get('changes', []) if c['field'] == 'productionNoteResponses')
        responses = json.loads(change['value']) if isinstance(change['value'], str) else change['value']
        response = next(r for r in responses if r.get('id') == scope['id'])
    except (ValueError, TypeError, KeyError, AttributeError, StopIteration):
        return None  # Unreadable envelopes stay in ordinary format repair.
    with connect(wb.db_path) as db:
        task = db.execute('SELECT * FROM task WHERE id=?', (run['task_id'],)).fetchone()
        latest = wb._latest_version(db, task['artifact_id'])
        content = json.loads(wb._version_of(db, latest, task['artifact_id'])['content'])
        basis = pn.context(db, task['episode_id'])
        if scope['id'] not in {n['id'] for n in basis['notes']}:
            return None
        proposed = {k: response[k] for k in ('id', 'owner', 'status', 'whereIds', 'reason') if k in response}
        proposed.setdefault('whereIds', [response['where']] if response.get('where') else [])
        problems = response_errors(stage, scope['id'], proposed, content, basis)
        if scope.get('expectedResponse') and any(response.get(k) != v for k, v in scope['expectedResponse'].items()):
            problems.append('登记结果未遵照专家决定，须核对事实后补正')
        if not problems:
            return None
    return dict(id=scope['id'], version=latest, problems=problems, reply=response)
