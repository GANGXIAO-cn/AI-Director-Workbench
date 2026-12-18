"""Close 07 visual reminders against the actual selected card images."""
import json

from . import imageorder, postimage, productionnotes
from .db import connect, transaction
from .executors.base import supports_images
from .imagechoices import raw_requirements
from .images import REGION_GUIDE, repair_regions


def _returned_repair(wb, cid, signature, images, receipt):
    """Resolve the same card's old order before using the new visual-review command."""
    verdict = receipt.get('result') or {}
    card = verdict.get('cardId')
    if verdict.get('action') != 'repair' or card not in images:
        return None
    waiting, candidate = [], None
    with transaction(wb.db_path) as db:
        for op in ('edit','generate'):
            command = f'{cid}:repair-image:{images[card]}:{op}:{signature}:{card}'
            row = db.execute("""SELECT r.batch_id,r.state,r.asset_version_id,r.submitted_at
                FROM command c JOIN image_batch b ON b.id=json_extract(c.result,'$.batchId')
                JOIN image_request r ON r.batch_id=b.id
                JOIN continuous_run run ON run.id=? AND run.episode_id=b.episode_id
                JOIN asset_need n ON n.episode_id=b.episode_id AND n.need_key=? AND n.removed=0
                JOIN asset_version v ON v.id=n.adopted_version_id AND v.id=?
                WHERE c.command_id=? AND c.kind='batch' AND b.operation=? AND b.count=1
                  AND b.state!='cancelled' AND json_extract(b.spec,'$.items[0].target.assetId')=v.asset_id
                  AND NOT coalesce(json_extract(b.spec,'$.items[0].target.grid'),0)
                  AND NOT EXISTS (SELECT 1 FROM image_request child WHERE child.replaces_id=r.id)""",
                (cid, card, images[card], command, op)).fetchone()
            if not row:
                continue
            if row['state'] == 'pending' and row['submitted_at'] is None:
                imageorder.retire_pending(wb, db, row['batch_id'], card)
            elif row['state'] in ('submitted','unknown','pending'):
                waiting.append(row['batch_id'])
            elif row['state'] == 'succeeded' and row['asset_version_id']:
                candidate = dict(cardId=card,versionId=row['asset_version_id'])
    if waiting:
        block = wb._recovery_block('need:'+card,'image_wait',role='image',batchIds=waiting)
        wb._continuous_problem(cid,'素材提醒修图等待原请求回执',blocks=[block])
    return candidate


def _repair_history(wb, cursor, note_id, signature):
    history = []
    for key, receipt in cursor.get('judgmentReceipts', {}).items():
        result = receipt.get('result') or {}
        if not key.startswith('素材提醒实图核验:') or key.endswith(':'+signature) or result.get('action') != 'repair':
            continue
        # Read the actual materials delivered to the expert, including for pre-upgrade repairs.
        rid = receipt.get('runId')
        if not rid:
            continue
        manifest = wb.store.run_dir(rid) / 'input-manifest.json'
        if not manifest.is_file():
            continue
        attachments = json.loads(manifest.read_bytes()).get('inputs', [])
        digest = next((a['sha256'] for a in attachments if a.get('role') == 'judgment_materials'), None)
        if digest and wb.store.blob_path(digest).is_file():
            original = json.loads(wb.store.blob_path(digest).read_bytes())
            if original.get('note', {}).get('id') == note_id:
                history.append((manifest.stat().st_mtime, dict(cardId=result['cardId'], reason=result['reason'])))
    return [item for _,item in sorted(history, key=lambda row:row[0])]


def _review_errors(answer, editable, candidate, decision_only):
    def text(field):
        return isinstance(answer.get(field),str) and bool(answer[field].strip())
    if not isinstance(answer,dict) or not text('reason'):
        return ['写明现有画面依据及采用取舍。']
    action = answer.get('action')
    if action == 'verified' and not decision_only:
        return []
    if action == 'use_existing' and text('limitation') and text('usage'):
        return []
    if candidate and action == 'use_returned' and answer.get('versionId') == candidate['versionId'] and candidate['cardId'] in editable:
        return []
    if (not decision_only and action == 'repair' and isinstance(answer.get('cardId'),str)
            and answer['cardId'] in editable and answer.get('finding') == 'visible_defect'
            and text('where') and text('observed') and text('expected')):
        if 'regions' in answer:
            try:
                repair_regions(answer['regions'])
            except ValueError as exc:
                return [str(exc)]
        return []
    return ['缺少尺寸或无法从画面确定时选 use_existing，填写 limitation 和 usage。仅可按本次允许的动作作决定。']


def review_cards(wb, eid, cards):
    """The image limit removes a card from review without certifying its appearance."""
    from .effectiveversions import image_choice
    with connect(wb.db_path) as db:
        locked = {item['card']['id'] for item in cards if image_choice(wb, db, eid, item['card']['id'])}
    return [item for item in cards if item['card']['id'] not in locked], sorted(locked)


def release_reason(locked):
    return '、'.join(locked) + ' 已达三版上限，沿用采用图，未再次核验'


def verify(wb, cid, eid, selected=None):
    from .continuous import PROGRESS, production_position
    from .continuous_images import MaterialWait
    run=wb._continuous_record(cid)
    if run['mode']!='fix' and production_position(run['cursor'])>=PROGRESS.index('plan'):
        return

    while True:
        with connect(wb.db_path) as db:
            # Expert mappings may live outside the author's draft.
            checks = productionnotes.context(db, eid)['imageChecks']
        for check in checks:
            cards = check['material']['cards']
            keys = {item['card']['id'] for item in cards}
            if check['resolved'] or selected is not None and keys.isdisjoint(selected):
                continue
            project = postimage.reminder(check['material'])
            if not project:
                break
            missing = [item['card']['id'] for item in cards if not item['versionId']]
            if missing:
                if selected is not None:
                    continue  # The full 07 pass will check this after its other cards arrive.
                wb._continuous_problem(cid, check['id']+' 等待实际素材图：'+'、'.join(missing),
                                       allow_content_repair=False)
            break
        else:
            return

        wb._continuous_checkpoint(cid)
        signature = check['signature']
        if not project:
            # A legacy lettering reminder is retired without claiming either a
            # preflight receipt or a visual result for the original order.
            wb._continuous_log(cid,'assets','fill_observation',signature,'仅涉及画面文字，出图后不再核字，未作实图核验。',
                               dict(recordKind='image_note_disposition',noteId=check['id'],textExcluded=True))
            continue
        cards = project['cards']
        cards, locked = review_cards(wb, eid, cards)
        keys.difference_update(locked)
        if not cards:
            wb._continuous_log(cid,'assets','fill_observation',check['signature'],release_reason(locked),
                               dict(recordKind='image_note_disposition',noteId=check['id'],lockedCards=locked))
            continue
        images = {item['card']['id']: item['versionId'] for item in cards}
        visual_key = productionnotes.visual_signature(dict(project, lockedCards=locked))
        with connect(wb.db_path) as db:
            prior = productionnotes.expert_visual_decision(db, eid, visual_key)
        if prior:
            # Link a changed note to its existing visual finding. Neither its
            # wording nor its report number is a reason to open the image again.
            detail = dict(json.loads(prior['detail']), noteId=check['id'], inheritedFrom=prior['ref'])
            wb._continuous_log(cid,'assets','fill_observation',signature,prior['reason'],detail)
            continue
        protected = {k for k, vid in images.items() if wb._director_adopted(eid, k, vid)}
        with connect(wb.db_path) as db:
            fixed = {row[0] for row in db.execute('SELECT asset_version_id FROM episode_role_baseline WHERE episode_id=?', (eid,))}
            fixed.update(r['versionId'] for r in raw_requirements(db, eid) if r.get('selectedBy') == 'user')
        protected.update(k for k, vid in images.items() if vid in fixed)
        material = dict(project, cards=cards, imageIds=list(dict.fromkeys(images.values())),
                        protectedCards=sorted(protected))
        with connect(wb.db_path) as db:
            evidence = db.execute("""SELECT reason,json_extract(detail,'$.versionId') FROM ai_decision
                WHERE episode_id=? AND ref=? AND kind='fill_observation'
                AND json_extract(detail,'$.recordKind')='note_evidence_image' AND reverted_at IS NULL
                ORDER BY rowid""",(eid,signature)).fetchall()
        cursor = wb._continuous_record(cid)['cursor']
        receipts = cursor.get('judgmentReceipts',{})
        old = receipts.get('素材提醒实图核验:'+signature,{})
        decision_only = bool(evidence) or (old.get('result') or {}).get('action') == 'supplement'
        candidate = _returned_repair(wb,cid,signature,{k:v for k,v in images.items() if k not in protected},old)
        review_key = signature+':visible-review' + (':'+','.join(sorted(keys)) if locked else '')
        material['previousCardRepairs'] = [r for r in _repair_history(wb,cursor,check['id'],review_key) if r['cardId'] in keys]
        if evidence:
            material['previousAssessment'] = evidence[-1][0]
            latest = receipts.get('素材提醒实图核验:'+signature+':'+str(evidence[-1][1]),{})
            if (latest.get('result') or {}).get('reason'):
                material['previousAssessment'] = latest['result']['reason']
        if candidate:
            material['returnedCandidate'] = candidate
        expert = wb.episode_expert(eid)
        if supports_images(wb.executors[expert['provider']],expert.get('model')):
            if candidate and candidate['versionId'] not in material['imageIds']:
                material['imageIds'].append(candidate['versionId'])
        else:
            job = wb.prepare_image_assess(eid,material['imageIds'],f'{cid}:note-images:{review_key}',
                                          context=dict(visualReminder=material),episode_review=True,expert07=True)
            wb._continuous_execute(cid,job['runId'])
            material['visualReview'] = wb.finish_image_assess(wb._continuous_record(cid)['cursor']['runId'])
            if candidate:
                job = wb.prepare_image_assess(eid,[candidate['versionId']],f'{cid}:candidate:{review_key}',
                                              need_key=candidate['cardId'],expert07=True)
                wb._continuous_execute(cid,job['runId'])
                material['returnedCandidateReview'] = wb.finish_image_assess(wb._continuous_record(cid)['cursor']['runId'])

        instruction = postimage.SCOPE + (
            '07 只查已采用素材图上肉眼可指出、影响其用途的明显穿帮。原卡、历史意见和06提醒是判断材料。'
            '画面可直接确认且可用：回复 {"action":"verified","reason":"画面依据及采用决定"}。'
            '没有原始尺寸、遮挡看不清、无法确认精确容纳或动态表演：请独立取舍，'
            '回复 {"action":"use_existing","reason":"保留哪些已有素材及依据","limitation":"无法确认什么","usage":"现有素材如何使用"}。'
            '估算或补图标注不算实测，不要求尺寸、量尺图或更多证明。'
        )
        if decision_only:
            instruction += '本条的原卡此前已被保留，遗留的是证明要求。只返回 use_existing、reason、limitation、usage，明确按已有素材如何制作，不登记为尺寸实测通过。'
        elif keys - protected:
            instruction += ('只有素材本身已画出明显穿帮，才可派修单张可修原卡：'
                            '{"action":"repair","finding":"visible_defect","cardId":"卡号","where":"画面位置",'
                            '"observed":"实际画错了什么","expected":"与已定外观或结构具体哪里冲突","reason":"局部修法"}。')
        if protected:
            instruction += ' protectedCards 内是只读图片，只能核对实际画面并记录限制和使用方式，不能修改或替换。'
        if candidate:
            instruction += '若已返回的修订图更合适，可选 use_returned，写 versionId 和 reason，直接沿用。'
        if not decision_only and keys - protected:
            instruction += REGION_GUIDE
        verdict,_ = wb._continuous_bounded_json(cid,'素材提醒实图核验',review_key,instruction,material,
            lambda a:_review_errors(a,keys-protected,candidate,decision_only),stage='asset_design')
        wb._continuous_checkpoint(cid)
        verdict = postimage.reminder_verdict(verdict)
        action = verdict['action']
        if action in ('verified','use_existing'):
            reason = verdict['reason']
            detail = dict(noteId=check['id'],images=images,action=action,visualSignature=visual_key,
                          reviewedRequirement=project['requirement'],textExcluded=True)
            if locked:
                detail['lockedCards'] = locked
                reason += '；' + release_reason(locked)
            if action == 'use_existing':
                detail.update(recordKind='image_note_disposition',limitation=verdict['limitation'],usage=verdict['usage'])
                reason += '；未确认：'+verdict['limitation']+'；采用办法：'+verdict['usage']
            else:
                detail['recordKind'] = 'image_note_disposition' if locked else 'verified_image_note'
            wb._continuous_log(cid,'assets','fill_observation',signature,reason,detail)
            continue
        if action == 'use_returned':
            verdict = dict(action='reuse',cardId=candidate['cardId'],versionId=candidate['versionId'],reason=verdict['reason'])

        key = verdict['cardId']
        vid = images[key]
        if wb._need(eid, key)['adopted_version_id'] != vid or wb._director_adopted(eid,key,vid):
            continue
        review = dict(selected={key: vid}, actionProtocol=1, noteCheck=review_key, referenceCards=images, decisions={vid: verdict})
        issues = [dict(type='other',where=verdict.get('where',key),
                       text=' '.join(verdict[k] for k in ('observed','expected','reason') if k in verdict))]
        try:
            failure = wb._repair_review_image(cid, eid, review, (key, issues))
        except MaterialWait as exc:
            wb._continuous_problem(cid, exc.reason, blocks=[wb._recovery_block('need:'+key, **exc.waiting())])
        if failure:
            wb._continuous_problem(cid, '素材提醒局部修图未完成：'+str(failure[1]), allow_content_repair=False)
