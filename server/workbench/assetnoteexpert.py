"""07 judgments attach to their input, never edit a manuscript or select an image."""
import json

from . import productionnotes as pn
from .db import connect, transaction, dumps
from .errors import Conflict, Rejected
from .executors.base import supports_images
from .storage import canonical, sha256_bytes

MAP_KIND = '07素材待验安排'
# Retained only to recognize receipts from the previous instruction.
OLD_SCOPE = '分场有别时附 sceneIds。'
SYSTEM_SCOPE = '适用场次由工作台沿用原提醒，不填写场号。只判断内容，理由可提及其他场次的衔接。'
MANUAL_INSTRUCTION = (
    ' 07素材待验安排：只判断本次给出的制作提醒在实际清单上如何落实。'
    '采用时在 reply 同一对象中附 noteAssignments 数组，同一提醒可有多项，不同职责分别保留。'
    f'每项写 id、owner、status、whereIds、reason，{SYSTEM_SCOPE}'
    '须看图时 owner=asset_design、status=pending，whereIds 列真实待验卡号，reason 写具体可见关系；'
    '单靠清单已经明确且无需看图时为 asset_design、applied，列实际卡号及依据。'
    '分镜动作或提示词表达另列 owner=plan 或 prompts、status=assigned，whereIds 留空数组，写明实际要求。'
    '不能让静态图证明动态动作，不能把候选图当作已经看过的图。'
)
INSTRUCTION = MANUAL_INSTRUCTION + (
    ' 普通制作专家模式的画面文字仅在出图前核对实际提示词。纯文字要求登记在对应卡，'
    '不派成图文字核验，不声称已核实图中文字。混合要求分开登记，'
    'pending 的 reason 只写非文字关系，如窗扇开口位置、门牌本体或服装款式。'
)
VISUAL = (
    '手动素材实图核验：导演已选择图片，核对本项可见关系，不改变选图，不要求另出证明图。'
    'reply 只交 JSON 对象。明确可见时 action=verified 并写 reason。'
    '遮挡、尺寸或动态关系无法证明时 action=use_existing，写 reason、limitation 和 usage（限制及采用办法）。'
    '若有肉眼可见的明显穿帮，action=repair，finding=visible_defect，列 cardId、where、observed、expected、reason，'
    '仅提供给导演参考，不自行修图。'
)


def _stamp(value):
    return sha256_bytes(canonical(value))


def _receipt(db, command, kind):
    saved = db.execute('SELECT result FROM command WHERE command_id=? AND kind=?', (command, kind)).fetchone()
    return json.loads(saved[0]) if saved else None


def _report(db, eid):
    report = db.execute("""SELECT v.id,v.content FROM artifact a JOIN version v ON v.id=a.adopted_version_id
                            WHERE a.episode_id=? AND a.stage='stress'""", (eid,)).fetchone()
    return (report[0], json.loads(report[1]).get('productionNotes', [])) if report else (None, [])


def _binding(eid, note, doc, notes):
    # Display numbering, row order and unrelated scenes do not change the judgment.
    scenes = set(note.get('sceneIds') or [])
    applicable = []
    for card in doc.get('assets', []):
        if scenes and card.get('sceneIds') and not scenes.intersection(card['sceneIds']):
            continue
        item = {k:v for k,v in card.items() if k not in ('title','name','evidenceStatus')}
        if item.get('sceneIds'):
            item['sceneIds'] = sorted(item['sceneIds'])
        applicable.append(item)
    body = pn.note_identity(note)
    if sum(pn.note_identity(n) == body for n in notes) > 1:
        body['id'] = note['id']  # Identical text from distinct sources cannot be silently merged.
    basis = [body, sorted(applicable, key=lambda c: c['id'])]
    invalid = _invalid_pending(doc, note)
    if invalid:
        basis.append(sorted({_stamp({k:v for k,v in r.items() if k not in ('id','reportVersionId','sourceNoteId')}) for r in invalid}))
    return '07-map:' + eid + ':' + _stamp(basis)


def bind_scenes(answer, notes, *, legacy=False):
    """Bind handoffs to their source without changing prose or the original reply."""
    if not isinstance(answer, dict) or not isinstance(answer.get('noteAssignments'), list):
        return answer
    scopes = {n['id']: n.get('sceneIds') or [] for n in notes}
    rows = []
    for row in answer['noteAssignments']:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or row['id'] not in scopes:
            rows.append(row)  # Leave unknown notes for the ordinary validation error.
            continue
        item = dict(row)
        supplied = item.pop('sceneIds', None)
        scenes = scopes[item['id']]
        if legacy and isinstance(supplied, list) and supplied:
            # Earlier instructions explicitly requested narrower per-item scopes.
            # Keep the applicable part without promoting a cited scene to a target.
            scenes = [s for s in scenes if s in supplied] or scenes
        # Image checks already carry the complete source note. Do not change their
        # evidence signatures by duplicating its scope on an unscoped image row.
        if scenes and (item.get('owner') in ('plan', 'prompts') or (legacy and supplied)):
            item['sceneIds'] = list(scenes)
        rows.append(item)
    return dict(answer, noteAssignments=rows)


def _valid(row, note, cards):
    if not isinstance(row, dict) or row.get('id') != note['id']:
        return False
    subject = (row.get('owner'), row.get('status'))
    if not isinstance(row.get('reason'), str) or not row['reason'].strip():
        return False
    scenes = row.get('sceneIds')
    if scenes is not None and (not isinstance(scenes, list) or not all(isinstance(v, str) for v in scenes)
                               or not set(scenes).issubset(note.get('sceneIds') or [])):
        return False
    if subject in (('plan', 'assigned'), ('prompts', 'assigned')):
        return not row.get('whereIds') and not row.get('where')
    if subject not in (('asset_design', 'applied'), ('asset_design', 'pending')):
        return False
    try:
        return set(pn.normalize_where_ids(row)) <= cards
    except ValueError:
        return False


def _invalid_pending(doc, note):
    cards = pn.identifiers('asset_design', doc)
    rows = doc.get('productionNoteResponses')
    return [r for r in rows if isinstance(r, dict) and r.get('id') == note['id']
            and r.get('owner') == 'asset_design' and r.get('status') == 'pending'
            and not _valid(r, note, cards)] if isinstance(rows, list) else []


def _missing(doc, basis):
    cards = pn.identifiers('asset_design', doc)
    known = set()
    notes = {n['id']: n for n in basis['notes']}
    for r in doc.get('productionNoteResponses') or []:
        key = r.get('id') if isinstance(r, dict) else None
        if not isinstance(key, str) or key not in notes:
            continue
        versions = basis.get('equivalentNoteReports', {}).get(key, [basis['reportVersionId']])
        if r.get('reportVersionId') not in versions:
            continue
        # Older applied records may contain only a valid card reference.
        check = dict(r, reason='已有卡片关联') if r.get('status') == 'applied' and not r.get('reason') else r
        if _valid(check, notes[key], cards):
            known.add(key)
    return [n for n in basis['notes'] if n['id'] not in known or any(
        r.get('reportVersionId') in basis['equivalentNoteReports'].get(n['id'], [])
        for r in _invalid_pending(doc, n))]


def ruling_errors(answer, content, basis):
    """Old receipts lack the optional field. Their missing items use the same local preparation."""
    if not isinstance(answer, dict) or 'noteAssignments' not in answer:
        return []
    rows = answer['noteAssignments']
    if not isinstance(rows, list):
        return ['noteAssignments 须为数组']
    notes = {n['id']: n for n in basis['notes']}
    cards = pn.identifiers('asset_design', content)
    for r in rows:
        key = r.get('id') if isinstance(r, dict) else None
        if not isinstance(key, str) or key not in notes or not _valid(r, notes[key], cards):
            return ['请按本次实际提醒、场次和素材卡说明待验关系或后续要求']
    return []


def with_assignments(db, eid, vid, doc):
    """Merge expert evidence into the read model. Legacy history stays byte-for-byte intact."""
    report, notes = _report(db, eid)
    if not notes:
        return doc
    rows = doc.get('productionNoteResponses')
    merged = list(rows) if isinstance(rows, list) else []
    for n in notes:
        saved = _receipt(db, _binding(eid, n, doc, notes), 'asset_note_map')
        if not saved:
            continue
        invalid = _invalid_pending(doc, n)
        if invalid:
            # Only the broken references are superseded in this projection. Keep every
            # valid sibling (including board handoffs) and the original immutable draft.
            merged = [r for r in merged if r not in invalid]
        for item in saved['rows']:
            current = dict(item, id=n['id'], reportVersionId=report)
            if current not in merged:
                merged.append(current)
    return dict(doc, productionNoteResponses=merged)


def keep_assignments(wb, eid, vid, rows, cid=None, *, expected_report=None, run_id=None):
    if not rows:
        return
    with transaction(wb.db_path) as db:
        version = db.execute("""SELECT v.content FROM version v JOIN artifact a ON v.artifact_id=a.id
                                WHERE a.episode_id=? AND a.stage='asset_design' AND v.id=?""", (eid, vid)).fetchone()
        if not version:
            raise Conflict('清单已变更，保留原核验回执')
        doc = json.loads(version[0])
        report, notes = _report(db, eid)
        if expected_report and report != expected_report:
            raise Conflict('制作提醒已更新，保留原判断')
        if doc.get('productionNoteResponses'):
            doc = pn._project(doc, pn._report_links(db,report,notes)[0])
        errors = ruling_errors(dict(noteAssignments=rows), doc, dict(notes=notes))
        if errors:
            raise Rejected('；'.join(errors), system=True)
        for n in notes:
            items = []
            for r in rows:
                if r['id'] != n['id']:
                    continue
                item = {k: r[k] for k in ('id', 'owner', 'status', 'whereIds', 'where', 'reason', 'sceneIds') if k in r}
                if item not in items:
                    items.append(item)
            if not items:
                continue
            key = _binding(eid, n, doc, notes)
            if not _receipt(db, key, 'asset_note_map'):
                result = dict(rows=items, report=report, version=vid, continuousId=cid, runId=run_id)
                wb._command(db, key, 'asset_note_map', [eid, key], lambda: result)


def _manual_judgment(wb, eid, kind, key, instruction, material, validate):
    """Use ordinary read-only expert jobs. Never resubmit a job with an unknown result."""
    problems = []
    for attempt in range(2):
        command = f'07-expert:{eid}:{key}:{attempt}'
        with connect(wb.db_path) as db:
            existing = _receipt(db, command, 'create_task')
            revision = db.execute("SELECT revision FROM artifact WHERE episode_id=? AND stage='asset_design'",
                                  (eid,)).fetchone()[0]
        if not existing:
            payload = material() if callable(material) else material
            job = wb.create_task(eid, 'asset_design', instruction + (' 本次只补正以下问题：' + '；'.join(problems) if problems else ''),
                                 discussion_only=True, workspace_revision=revision, creation_role='expert',
                                 executor=dict(create=wb.episode_expert(eid)), command_id=command,
                                 correction_of=rid if attempt else None,
                                 bounded_judgment=dict(kind=kind, materials=payload))
        else:
            job = existing
        with connect(wb.db_path) as db:
            # A director-initiated retry remains part of the same expert task.
            rid = db.execute("""SELECT id FROM run WHERE task_id=(SELECT task_id FROM run WHERE id=?)
                                ORDER BY rowid DESC LIMIT 1""", (job['runId'],)).fetchone()[0]
        wb.execute_run(rid)  # only claims a queued request
        with connect(wb.db_path) as db:
            run = db.execute("""SELECT r.status,r.reason,r.format_attempts,t.goal
                                FROM run r JOIN task t ON t.id=r.task_id WHERE r.id=?""", (rid,)).fetchone()
            reply = db.execute("SELECT text FROM message WHERE run_id=? AND role='assistant' ORDER BY seq DESC LIMIT 1",
                               (rid,)).fetchone()
        if run['status'] != 'succeeded':
            raise Rejected(kind + '尚未完成，已保留原请求。' + str(run['reason'] or ''), system=True)
        if not reply:
            raise Rejected(kind + '已返回，等候取回原回执。', system=True)
        try:
            from .intake import unique_pairs
            answer = json.loads(reply[0],object_pairs_hook=unique_pairs)
            if kind == MAP_KIND:
                answer = bind_scenes(answer, material['productionNotes'], legacy=OLD_SCOPE in run['goal'])
            problems = validate(answer)
        except (KeyError, TypeError, ValueError):
            problems = ['请返回符合要求的 JSON 对象']
        if not problems:
            return answer, rid
        if run['format_attempts']:
            break
    raise Rejected(kind + '未能确认：' + '；'.join(problems), system=True)


def _past_07(db, eid):
    return db.execute("""SELECT 1 FROM artifact WHERE episode_id=? AND stage IN ('plan','prompts','publish')
                         AND adopted_version_id IS NOT NULL LIMIT 1""", (eid,)).fetchone()


def assert_prepared(db, art, version_id):
    """Recheck the live report inside the adoption transaction, without dispatching anything."""
    eid = art['episode_id']
    if _past_07(db, eid) or not _report(db, eid)[1]:
        return
    source = db.execute("SELECT content FROM version WHERE id=? AND artifact_id=?", (version_id, art['id'])).fetchone()
    doc = pn.effective_design(db, eid, version_id, json.loads(source[0]))
    if _missing(doc, pn.context(db, eid)):
        raise Conflict('制作提醒已更新，请沿用已保存的清单和核验回执继续')


def claim_assignment(wb, db, eid, rid, cid, key, receipt):
    """Persist the run and its owner together, before the startup worker can see it."""
    from .continuous import Halt, UserChange
    owner = db.execute("SELECT state,cursor FROM continuous_run WHERE id=? AND episode_id=?", (cid, eid)).fetchone()
    if not owner or owner['state'] != 'running':
        raise Halt()
    cursor = json.loads(owner['cursor'])
    if cursor.get('pendingUserChange'):
        raise UserChange()
    receipts = cursor.setdefault('judgmentReceipts', {})
    # A changed checklist or rule invalidates an unsent assignment for the old
    # inputs. Do not drain it after the current assignment or reinterpret its reply.
    stale = {a.get('actualRunId') or a['runId'] for name, saved in receipts.items()
             if name.startswith(MAP_KIND + ':') and (name != key or saved.get('basisHash') != receipt['basisHash'])
             for a in saved.get('attempts', [])}
    for old in stale.intersection(cursor['queue']):
        if db.execute("SELECT 1 FROM run WHERE id=? AND status='queued'", (old,)).fetchone():
            wb._finish(old, 'stopped', reason='原待验依据已更新，按当前清单核对', db=db)
    receipts[key] = dict(receipt, attempts=[*receipt['attempts'], dict(runId=rid)])
    if rid not in cursor['ownedRuns']:
        cursor['ownedRuns'].append(rid)
    cursor['queue'] = [rid, *(item for item in cursor['queue'] if item != rid and item not in stale)]
    cursor.update(runId=rid, phase='judgment', judgmentKind=MAP_KIND)
    db.execute('UPDATE continuous_run SET cursor=?,updated_at=? WHERE id=?', (dumps(cursor), wb.clock(), cid))


def prepare_adoption(wb, artifact_id, version_id, expected_adopted_version_id, command_id, continuous_id=None):
    """Resolve only missing 07 assignments before committing adoption. No model call inside a transaction."""
    with connect(wb.db_path) as db:
        art = db.execute("SELECT * FROM artifact WHERE id=? AND stage='asset_design'", (artifact_id,)).fetchone()
        if not art or art['adopted_version_id'] != expected_adopted_version_id or art['adopted_version_id'] == version_id:
            return
        eid = art['episode_id']
        if _past_07(db, eid) or not _report(db, eid)[1]:
            return
        if db.execute("SELECT 1 FROM command WHERE command_id=?", (command_id,)).fetchone():
            return
        wb._require_stress_clearance(db, eid)
        version = wb._version_of(db, version_id, artifact_id)
        if not wb.adoption_gate(version_id, db)['adoptable']:
            return
        doc = pn.effective_design(db, eid, version_id, json.loads(version['content']))
        basis = pn.context(db, eid)
    _prepare(wb, eid, version_id, doc, basis, continuous_id)


def prepare_current(wb, eid, continuous_id=None):
    """Resume a previously adopted 07 list whose report still lacks a concrete judgment."""
    with connect(wb.db_path) as db:
        if _past_07(db, eid) or not _report(db, eid)[1]:
            return
        vid = db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='asset_design'",
                         (eid,)).fetchone()
        if not vid or not vid[0]:
            return
        basis = pn.context(db, eid)
    if continuous_id:
        from .continuous import PROGRESS, production_position
        run = wb._continuous_record(continuous_id)
        if run['mode'] != 'fix' and production_position(run['cursor']) >= PROGRESS.index('plan'):
            return
    _prepare(wb, eid, vid[0], basis['stages']['asset_design'], basis, continuous_id)


def _pending_from_order(wb, eid, vid, doc, notes):
    """Only an explicit future image check survives a failed rewrite of its own base."""
    from . import effectiveversions, localrevision
    with connect(wb.db_path) as db:
        saved = effectiveversions.receipt(db, vid) or {}
        order = saved.get('failedOrder', {}).get('scope', {})
        if (not saved.get('failedRun') or order.get('versionId') != vid or not order.get('registrationBasis')
                or order['registrationBasis'] != localrevision.registration_basis(db, eid, 'asset_design')):
            return []
    edits = [*order.get('reminderEdits', []), order.get('localEdit'), order.get('reminderEdit')]
    cards = pn.identifiers('asset_design', doc)
    rows = []
    for note in notes:
        scoped = [e.get('expectedResponse') for e in edits if e and e.get('field') == localrevision.NOTES
                  and e.get('id') == note['id']]
        # An "applied" response may depend on a change that never made it into
        # the selected checklist. Ask about that reminder instead of asserting it.
        if scoped and all(_valid(r, note, cards) and r['status'] == 'pending' for r in scoped):
            rows.extend(scoped)
    return rows


def _prepare(wb, eid, version_id, doc, basis, continuous_id):
    notes = _missing(doc, basis)
    if notes and continuous_id:
        pending = _pending_from_order(wb, eid, version_id, doc, notes)
        if pending:
            wb._continuous_checkpoint(continuous_id)
            keep_assignments(wb, eid, version_id, pending, continuous_id, expected_report=basis['reportVersionId'])
            known = {r['id'] for r in pending}
            notes = [n for n in notes if n['id'] not in known]
    if not notes:
        return
    material = dict(productionNotes=notes, assets=doc['assets'])
    invalid = [r for n in notes for r in _invalid_pending(doc, n)
               if r.get('reportVersionId') in basis['equivalentNoteReports'].get(n['id'], [])]
    if invalid:
        material['pendingRequirements'] = [{k:v for k,v in r.items() if k in ('id','reason','sceneIds','whereIds','where')}
                                           for r in invalid]
    key = _stamp(sorted(_binding(eid, n, doc, basis['notes']) for n in notes))
    def validate(answer):
        if not isinstance(answer, dict) or not answer.get('noteAssignments'):
            return ['请提供待验安排或具体后续要求']
        issues = ruling_errors(answer, doc, dict(notes=notes))
        if issues:
            return issues
        present = {r['id'] for r in answer['noteAssignments']}
        return [n['id'] + ' 缺少判断' for n in notes if n['id'] not in present]
    kind = MAP_KIND
    rid = None
    if continuous_id:
        answer, _ = wb._continuous_bounded_json(continuous_id, kind, key, INSTRUCTION, material,
                                                validate, stage='asset_design')
        wb._continuous_checkpoint(continuous_id)
    else:
        answer, rid = _manual_judgment(wb, eid, kind, key, MANUAL_INSTRUCTION, material, validate)
    keep_assignments(wb, eid, version_id, answer['noteAssignments'], continuous_id,
                     expected_report=basis['reportVersionId'], run_id=rid)


def manual_result(db, eid, signature):
    return _receipt(db, '07-check:' + eid + ':' + signature, 'asset_note_check')


def _manual_check(wb, eid, check):
    from .imagenotes import _review_errors, review_cards, release_reason
    sig = check['signature']
    cards, locked = review_cards(wb, eid, check['material']['cards'])
    images = {item['card']['id']: item['versionId'] for item in cards}
    if not cards:
        kind = 'image_note_disposition'
        result = dict(reason=release_reason(locked), recordKind=kind,
                      detail=dict(recordKind=kind, noteId=check['id'], lockedCards=locked))
        return _save_check(wb, eid, sig, result)
    def evidence():
        material = dict(check['material'], cards=cards, imageIds=list(dict.fromkeys(images.values())))
        expert = wb.episode_expert(eid)
        if not supports_images(wb.executors[expert['provider']], expert.get('model')):
            job = wb.prepare_image_assess(eid, material['imageIds'], '07-read:' + eid + ':' + sig,
                                          context=dict(visualReminder=material), episode_review=True)
            wb.execute_run(job['runId'])
            material['visualReview'] = wb.finish_image_assess(job['runId'])
            material.pop('imageIds')
        return material
    verdict, rid = _manual_judgment(wb, eid, '手动素材实图核验', sig, VISUAL, evidence,
                                    lambda a: _review_errors(a, set(images), None, False))
    action = verdict['action']
    kind = {'verified': 'verified_image_note', 'use_existing': 'image_note_disposition',
            'repair': 'manual_image_defect'}[action]
    reason = verdict['reason']
    if action == 'use_existing':
        reason += '；未确认：' + verdict['limitation'] + '；采用办法：' + verdict['usage']
    elif action == 'repair':
        reason = f"{verdict['cardId']} {verdict['where']}：{verdict['observed']}。{reason}"
    if locked:
        reason += '；' + release_reason(locked)
        if action == 'verified':
            kind = 'image_note_disposition'
    detail = dict(verdict, recordKind=kind, images=images, noteId=check['id'], runId=rid)
    if locked:
        detail['lockedCards'] = locked
    result = dict(reason=reason, recordKind=kind, detail=detail)
    return _save_check(wb, eid, sig, result)


def _save_check(wb, eid, sig, result):
    with transaction(wb.db_path) as db:
        return wb._command(db, '07-check:' + eid + ':' + sig, 'asset_note_check', [eid, sig], lambda: result)


def verify_manual(wb, eid, selected=None, design_version=None):
    """Check a director's real choices, without changing the choice or initiating a repair."""
    from .postimage import visual_part
    warnings = []
    with connect(wb.db_path) as db:
        if _past_07(db, eid) or not _report(db, eid)[1]:
            return warnings
        if db.execute("""SELECT 1 FROM continuous_run WHERE episode_id=? AND
                   state IN ('running','waiting_external','paused')""", (eid,)).fetchone():
            return warnings
        if design_version and not db.execute("""SELECT 1 FROM artifact WHERE episode_id=? AND stage='asset_design'
                                              AND adopted_version_id=?""", (eid, design_version)).fetchone():
            return warnings
    if selected is not None:
        try:
            prepare_current(wb, eid)
        except (Conflict, Rejected) as exc:
            warnings.append(f"素材提醒待核对，已保留导演选图。{exc}")
    with connect(wb.db_path) as db:
        checks = pn.context(db, eid)['imageChecks']
    for check in checks:
        cards = check['material']['cards']
        if any(not c['versionId'] for c in cards):
            continue
        if selected is not None and not any(c['card']['id'] in selected for c in cards):
            continue
        if check['resolved']:
            # Expert 07 reviewed the physical clauses only. A manual check may
            # inherit that finding only if it covers the complete reminder.
            material = check['material']
            clauses = (material['note'].get('note',''), material['requirement'])
            if not check['detail'].get('textExcluded') or all(visual_part(s)==s for s in clauses):
                continue
        with connect(wb.db_path) as db:
            saved = manual_result(db, eid, check['signature'])
        try:
            result = saved or _manual_check(wb, eid, check)
        except (Conflict, Rejected) as exc:
            warnings.append(f"{check['id']} 实图待核验，已保留导演选图。{exc}")
            continue
        if result['recordKind'] == 'manual_image_defect':
            warnings.append(result['reason'])
    return warnings
