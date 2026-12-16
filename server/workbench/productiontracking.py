"""Read-only director view. A saved response is never proof that an image was checked."""
import json

from . import decisions, noteitems, productionnotes as pn, promptbasis, workflow
from .errors import Rejected, row


def _records(value):
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _labels(values):
    return [v for v in values if isinstance(v, str) and v.strip()] if isinstance(values, list) else []


def _text(value):
    return value if isinstance(value, str) else ''


def _decisions(wb, db, eid, version, doc):
    stage = version['stage']
    if stage not in workflow.ORDER:
        return []
    frozen = {d['code']: d for d in decisions.supplied_decisions(wb, db, version)}
    records = [dict(d, scenes=json.loads(d['scope_value'])) for d in db.execute(
        'SELECT * FROM director_decision WHERE episode_id=? ORDER BY rowid', (eid,))
        if d['code'] in frozen or (d['state'] == 'active' and
            d['origin_stage'] in workflow.ORDER[:workflow.ORDER.index(stage) + 1])]
    # A historical prompt must not pick up a different board's scene associations.
    plan = doc if stage == 'plan' else {}
    if stage == 'prompts' and records and doc.get('decisionNotes'):
        from .videogroups import read
        board = read(db,eid,wb._adopted_content(db, eid, 'plan') or {})
        matched = promptbasis.match_segments(db, eid, version['id'], board, entries=doc.get('segments'))['matched']
        plan = dict(shots=[s for s in board.get('shots', []) if s.get('segment') in matched])
    evidence = decisions.valid_notes(records, stage, doc, plan)
    return [dict(code=d['code'], text=d['text'], stage=d['origin_stage'], scenes=d['scenes'],
                 active=d['state'] == 'active', provided=frozen.get(d['code'], {}).get('text') == d['text'],
                 evidence=[n for n in evidence if n['decision'] == d['code']]) for d in records]


def _original_report(wb, db, eid, version, doc):
    """Drafts and old versions use their own frozen sources, never today's image verdicts."""
    if version['stage'] == 'stress':
        return version['id'], version['display_no'], doc.get('productionNotes')
    refs = {r['reportVersionId'] for r in _records(doc.get('productionNoteResponses'))
            if isinstance(r.get('reportVersionId'), str)}
    try:
        for entry in wb._version_materials(db, version, {'production_note_assignments'}):
            saved = json.loads(entry['text'])
            if isinstance(saved, dict) and isinstance(saved.get('reportVersionId'), str):
                refs.add(saved['reportVersionId'])
    except (OSError, ValueError, TypeError, KeyError, Rejected):
        # Missing or damaged inputs cannot establish provenance.
        pass
    if len(refs) == 1:
        report = db.execute("""SELECT v.id,v.display_no,v.content FROM version v JOIN artifact a
            ON a.id=v.artifact_id WHERE v.id=? AND a.episode_id=? AND a.stage='stress'""",
            (next(iter(refs)), eid)).fetchone()
        if report:
            return report['id'], report['display_no'], json.loads(report['content']).get('productionNotes')
    return None, None, []


def _image_item(check, images, choices):
    material = check['material']
    cards = material['cards']
    detail = check.get('detail') or {}
    status = 'pending'
    result = check.get('resolved') or ''
    if check.get('verified'):
        status = 'verified'
    elif result:
        status = 'limited' if detail.get('limitation') and detail.get('usage') else 'unverified'
    elif detail.get('action') == 'repair' or detail.get('recordKind') == 'manual_image_defect':
        status = 'defect'
        result = '　'.join(_text(detail.get(field)) for field in ('where','observed','reason') if detail.get(field))
    matched = []
    for c in cards:
        vid, key = c['versionId'], c['card']['id']
        if vid in images:
            matched.append(dict(images[vid], cardId=key, adoptedBy=choices.get((key, vid))))
    return dict(stage='asset_design', status=status, whereIds=[c['card']['id'] for c in cards],
                sceneIds=_labels(check['row'].get('sceneIds')), requirement=_text(material['requirement']),
                reason=_text(result), limitation=_text(detail.get('limitation')), usage=_text(detail.get('usage')),
                images=matched)


def _items(db, eid, basis, selected):
    """Keep per-card checks separate from further responsibilities sharing their note ID."""
    checks = basis.get('imageChecks', [])
    ids = {c['versionId'] for check in checks for c in check['material']['cards'] if c.get('versionId')}
    images, choices = {}, {}
    if ids:
        choices = {(r['need_key'], r['adopted_version_id']): r['adopted_by'] for r in db.execute(
            'SELECT need_key,adopted_version_id,adopted_by FROM asset_need WHERE episode_id=? AND removed=0', (eid,))}
        images = {r['id']: dict(name=r['name'], number=r['version_no'], sha256=r['sha256']) for r in db.execute(
            """SELECT av.id,a.name,av.version_no,av.sha256 FROM asset_version av JOIN asset a ON av.asset_id=a.id
            WHERE av.id IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(ids)),))}
    result = []
    for note in _records(basis.get('notes')):
        key = note.get('id')
        valid_sources = basis['equivalentNoteReports'].get(key, [])
        items = []
        for stage, content in basis['stages'].items():
            if stage not in selected:
                continue
            version = selected[stage]
            stage_checks = [c for c in checks if c['id'] == key] if stage == 'asset_design' else []
            for check in stage_checks:
                items.append(dict(_image_item(check, images, choices), recordedAt=stage, versionId=version['id'],
                                  displayNo=version['display_no']))
            for r in noteitems.distinct(_records(content.get('productionNoteResponses'))):
                if r.get('id') != key or r.get('reportVersionId') not in valid_sources:
                    continue
                try:
                    locations = pn.normalize_where_ids(r)
                except ValueError:
                    locations = []
                owner = _text(r.get('owner'))
                if owner == 'acting':
                    owner = 'plan'
                if any(r == check['row'] or (check['resolved'] and r == dict(
                        check['row'], status='applied', reason=check['resolved'])) for check in stage_checks):
                    continue
                linked = owner == stage and locations and set(locations) <= pn.identifiers(stage, content)
                status = ('pending' if linked and r.get('status') == 'pending' else
                          'linked' if linked else 'assigned' if r.get('status') in ('assigned','reassign')
                          else 'unverified')
                items.append(dict(stage=owner, status=status, recordedAt=stage, displayNo=version['display_no'],
                                  versionId=version['id'], whereIds=locations if linked else [],
                                  reason=_text(r.get('reason')), sceneIds=_labels(r.get('sceneIds'))))
        result.append(dict(id=key, note=note.get('note', ''), sceneIds=_labels(note.get('sceneIds')), items=items))
    return result


def read_status(wb, db, eid, version_id=None):
    wb._episode_in(db, eid)
    current = {r['stage']: r for r in db.execute("""SELECT a.stage,v.id,v.display_no
        FROM artifact a JOIN version v ON v.id=a.adopted_version_id WHERE a.episode_id=?""", (eid,))}
    summary = dict(notes=[], reportNo=None, decisions=[], current=True)
    if version_id is not None:
        version = row(db, """SELECT v.*,a.stage,EXISTS(SELECT 1 FROM review WHERE version_id=v.id) AS reviewed
            FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE a.episode_id=? AND v.id=?""",
            eid, version_id, missing='本集没有这份稿件')
        doc = json.loads(version['content'])
        stage = version['stage']
        summary.update(current=stage in current and current[stage]['id'] == version_id,
                       displayNo=version['display_no'], reviewed=bool(version['reviewed']),
                       derived=not version['source_run_id'] and bool(version['base_id']),
                       decisions=_decisions(wb, db, eid, version, doc))
        if stage not in (*pn.STAGES, 'stress'):
            return summary
        if not summary['current']:
            rid, number, notes = _original_report(wb, db, eid, version, doc)
            basis = dict(notes=notes, stages={stage: doc} if stage in pn.STAGES else {},
                         equivalentNoteReports={n.get('id'): [rid] for n in _records(notes)})
            return dict(summary, reportNo=number, reportVersionId=rid, notes=_items(db, eid, basis, {stage:version}))
    if 'stress' in current:
        basis = pn.context(db, eid)
        summary.update(reportNo=current['stress']['display_no'], reportVersionId=current['stress']['id'],
                       notes=_items(db, eid, basis, current))
    return summary
