"""Read independently produced manuscripts and their current downstream acceptance."""
import json

from . import shooting
from .db import dumps, new_id
from .storycheck import check_story
from .manuscriptparts import EARLY

LIMIT = 3


def unchanged_draft(stage, content, parent):
    """Registration and a verbatim return still belong to the underlying draft."""
    if stage not in EARLY or not parent:
        return False
    from .manuscriptscope import NON_BODY_REGISTRATION_KEYS
    previous = json.loads(parent)
    return all(content.get(k) == previous.get(k)
               for k in (content.keys() | previous.keys()) - NON_BODY_REGISTRATION_KEYS)


def writes_manuscript(manifest):
    """Discussion and judgment runs can use the same transport as a revision."""
    return manifest.get('purpose') in ('create', 'revise', 'parallel') and not any(
        manifest.get(key) for key in ('stageDialogue', 'contextProfile', 'judgmentKind',
                                      'discussionOnly', 'storyComparisonSource', 'locateManuscript'))


def handoff(cursor, rid, stage, selected):
    """Consume only the superseded writer. Keep its evidence and any other queued work."""
    cursor['queue'] = [item for item in cursor['queue'] if item != rid]
    for key in ('runId', 'waitingRun'):
        if cursor.get(key) == rid:
            cursor[key] = None
    if stage == 'asset_design':
        # The selection is durable, but adoption still owes the expert's missing assignments.
        cursor['pendingAssetRelease'] = selected
        if (cursor.get('nextRepair') or {}).get('stage') == stage:
            cursor['nextRepair'] = None


def recover_asset_handoff(wb, db, cid, eid, cursor):
    """Older cursors may still have the failed writer ahead of a saved assignment job."""
    if not cursor.get('queue') or cursor.get('pendingAssetRelease'):
        return
    head = cursor['queue'][0]
    saved = db.execute("""SELECT d.ref FROM ai_decision d JOIN run r ON r.id=?
        WHERE d.continuous_id=? AND d.episode_id=? AND d.stage='asset_design'
        AND d.kind='decide_skip' AND d.reverted_at IS NULL AND r.status='failed'
        AND json_extract(d.detail,'$.recordKind')='effective_release'
        AND json_extract(d.detail,'$.failedRun')=r.id ORDER BY d.rowid DESC LIMIT 1""",
        (head, cid, eid)).fetchone()
    if saved:
        art = db.execute("SELECT * FROM artifact WHERE episode_id=? AND stage='asset_design'", (eid,)).fetchone()
        if art and prior_fallback(db, *manuscripts(wb, db, art)) == saved[0]:
            handoff(cursor, head, 'asset_design', saved[0])


def manuscripts(wb, db, art):
    """A saved director edit opens a round. Internal merges and unproven manual rows do not."""
    marker = db.execute("""SELECT command_id,json_extract(result,'$.afterVersion') FROM command
        WHERE kind='director_round' AND json_extract(result,'$.artifact')=? ORDER BY rowid DESC LIMIT 1""",
        (art['id'],)).fetchone()
    rows = db.execute("""SELECT v.*, r.task_id, r.purpose, r.status AS run_status, i.inherited,
            b.content AS original,
            EXISTS(SELECT 1 FROM command c WHERE c.kind='save_manual'
              AND json_extract(c.result,'$.versionId')=v.id AND NOT EXISTS (
                SELECT 1 FROM continuous_run cr WHERE cr.episode_id=? AND
                substr(c.command_id,1,length(cr.id)+1)=cr.id||':')) AS director_edit
        FROM version v LEFT JOIN run r ON r.id=v.source_run_id
        LEFT JOIN version b ON b.id=v.base_id
        LEFT JOIN expert_rule_item i ON i.subject=v.artifact_id AND i.ref=v.id
        WHERE v.artifact_id=? AND v.rowid>? ORDER BY v.rowid""", (art['episode_id'],art['id'],marker[1] if marker else 0))
    candidates = {}
    start = marker[0] if marker else None
    for v in rows:
        if v['origin'] == 'manual' and v['director_edit'] and not v['inherited']:
            # Saving an unfinished or unchanged form is not a new creative instruction.
            content = json.loads(v['content'])
            if v['original'] and (unchanged_draft(art['stage'],content,v['original']) or content == json.loads(v['original'])):
                continue
            if wb.adoption_gate(v['id'], db)['formatErrors']:
                continue
            if art['stage'] == 'story' and check_story(content):
                continue
            candidates.clear()
            start = v['id']
        elif v['origin'] == 'ai' and v['task_id'] and v['run_status']=='succeeded' and not v['inherited']:
            if art['stage'] in EARLY and unchanged_draft(art['stage'],json.loads(v['content']),v['original']):
                continue
            candidates[v['task_id']] = v
        elif art['stage'] == 'asset_design' and candidates and v['inherited'] and v['origin'] == 'combined':
            # The expert's registrations are the readable copy of the same checklist.
            # Extend only its direct chain, never a sibling draft or a partial card batch.
            from . import localrevision
            task = next(reversed(candidates))
            parent = candidates[task]
            if localrevision.reminder_copy(v) and v['base_id'] == parent['id']:
                before, after = json.loads(parent['content']), json.loads(v['content'])
                before.pop(localrevision.NOTES, None)
                after.pop(localrevision.NOTES, None)
                if before == after:
                    candidates[task] = v
    valid = []
    for v in candidates.values():
        content = json.loads(v['content'])
        if wb.adoption_gate(v['id'], db)['formatErrors']:
            continue
        if art['stage'] == 'prompts':
            eid = art['episode_id']
            from .videogroups import read
            plan = read(db,eid,wb._adopted_content(db, eid, 'plan') or {})
            if set(content.get('segments', {})) != {row['id'] for row in plan.get('segments', [])}:
                continue
            if wb._continuous_reference_gaps(eid, content):
                continue
            product = wb.product_placements(eid, candidate=content, use_adopted=True)
            if product['verified'] < product['minimum'] or any(
                    r.get('issue') == '采用提示词的对应段未引用该商品参考' for r in product['records']):
                continue
        if art['stage'] in ('script','plan') and shooting.writing_problems(
                art['stage'], content, wb._adopted_content(db, art['episode_id'], 'script')):
            continue
        if art['stage']=='story' and (not content.get('title') or check_story(content)):
            continue
        valid.append(v['id'])
    return start, valid


def prior_fallback(db, start, valid):
    if not valid:
        return None
    saved=receipt(db,valid[-1])
    if saved and saved.get('failedRun') and saved.get('roundStart')==start and saved.get('validVersions')==valid:
        return valid[-1]


def release(wb, db, cid, art, *, candidate=None, failed=None):
    start, valid = manuscripts(wb, db, art)
    fallback=prior_fallback(db,start,valid)
    if fallback:
        return fallback
    if not valid or (not failed and len(valid)<LIMIT):
        return None
    prior = art['adopted_version_id']
    selected = valid[-1]
    if not failed and (len(valid)>LIMIT or candidate != valid[-1]) and prior in valid:
        selected = prior
    detail = dict(recordKind='effective_release', roundStart=start, validVersions=valid,
                  effectiveCount=len(valid), versionId=selected, failedRun=failed)
    def record():
        source = db.execute("SELECT base_id FROM version WHERE id=?", (selected,)).fetchone()
        detail['baseVersionId'] = source[0]
        first = db.execute("""SELECT id FROM review WHERE version_id IN
            (WITH RECURSIVE lineage(id,base_id) AS (
                SELECT id,base_id FROM version WHERE id=?
                UNION SELECT v.id,v.base_id FROM version v JOIN lineage l ON l.base_id=v.id WHERE v.artifact_id=?
            ) SELECT id FROM lineage)
            AND coalesce(scope,'')='' ORDER BY rowid DESC LIMIT 1""", (selected,art['id'])).fetchone()
        if first:
            detail['firstReviewId'] = first[0]
        problems = db.execute("""SELECT loc,reason FROM issue WHERE review_id IN
            (SELECT id FROM review WHERE version_id=?) ORDER BY ordinal""", (selected,))
        detail['remainingIssues'] = [dict(r) for r in problems]
        if failed:
            r = db.execute('SELECT diagnostic,manifest_relpath,reason FROM run WHERE id=?',(failed,)).fetchone()
            detail['diagnostic'] = r[0] if r else None
            if r and r['manifest_relpath']:
                manifest, _ = wb.store.load_manifest(r['manifest_relpath'])
                order = db.execute('SELECT reason,detail FROM ai_decision WHERE id=? AND episode_id=?',
                                   (manifest.get('repairDecision'), art['episode_id'])).fetchone()
                if order:
                    detail['failedOrder'] = dict(reason=order['reason'], scope=json.loads(order['detail']))
                batch = manifest.get('assetBatch')
                if art['stage'] == 'asset_design' and batch:
                    # The fallback is the last complete checklist. A card saved in
                    # an unfinished batch is recoverable, but not in that checklist.
                    detail['assetBatch'] = batch
                    pending = batch['pendingAssetIds']
                    failure = r['diagnostic'] or r['reason'] or '返修补正失败'
                    summary = f"素材卡 {pending[0]} 补正失败，沿用上一份完整清单。{failure}"
                    if len(pending) > 1:
                        summary += ' 尚未处理：' + '、'.join(pending[1:]) + '。'
                    if batch['completedAssetIds']:
                        summary += ' 已保存但未采用：' + '、'.join(batch['completedAssetIds']) + '。'
                    detail['remainingIssues'].append(dict(
                        loc=dumps(dict(field='assets', ids=batch['assetIds'])), reason=summary))
        reason = '补正失败，沿用上一有效版' if failed else '按有效版本上限采用'
        db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                   (new_id(),cid,art['episode_id'],art['stage'],'decide_skip',selected,reason,dumps(detail),wb.clock()))
        return selected
    return wb._command(db, f"{cid}:effective-release:{art['id']}:{start}:{selected}:{failed or 'cap'}",
                       'effective_release', [start, selected, failed], record)


def receipt(db, vid):
    row = db.execute("""SELECT detail FROM ai_decision WHERE ref=? AND kind='decide_skip'
        AND reverted_at IS NULL AND json_extract(detail,'$.recordKind')='effective_release'
        ORDER BY rowid DESC LIMIT 1""", (vid,)).fetchone()
    return json.loads(row[0]) if row else None


def image_choice(wb, db, eid, key):
    """Return the image to keep when this card has three independently returned usable images."""
    from .images import image_size
    need = db.execute("SELECT id,adopted_version_id FROM asset_need WHERE episode_id=? AND need_key=?",
                      (eid, key)).fetchone()
    if not need:
        return None
    marker = db.execute("""SELECT json_extract(result,'$.afterBatch') FROM command WHERE kind='set_asset_need'
        AND json_extract(result,'$.directorImageRound')=? ORDER BY rowid DESC LIMIT 1""", (need['id'],)).fetchone()
    candidates = db.execute("""SELECT DISTINCT v.id,v.sha256,b.size FROM asset_need_candidate c
        JOIN asset_version v ON v.id=c.version_id JOIN image_request r ON r.asset_version_id=v.id
        JOIN image_batch b ON b.id=r.batch_id WHERE c.need_id=? AND b.episode_id=? AND r.state='succeeded'
        AND b.rowid>? ORDER BY v.created_at, v.rowid""", (need['id'], eid, marker[0] if marker else 0)).fetchall()
    if len(candidates) < LIMIT:
        return None
    def usable(digest, dimensions=None):
        try:
            from .storage import sha256_bytes
            raw = wb.store.read_blob(digest)
            size = image_size(raw) if sha256_bytes(raw)==digest else None
            return bool(size and (not dimensions or size == tuple(map(int, dimensions.split('x')))))
        except (OSError, ValueError):
            return False
    valid = [r['id'] for r in candidates if usable(r['sha256'], r['size'])]
    if len(valid) < LIMIT:
        return None
    current = need['adopted_version_id']
    if current and (current in valid or usable(wb.asset_version(current, db)['sha256'])):
        return current
    return valid[-1]


def cut_ledger(folder, revision):
    path = folder / "effective-cuts.json"
    ledger = json.loads(path.read_bytes()) if path.is_file() else {}
    if ledger.get('revision') != revision:
        return dict(revision=revision, plan=[], movie=[])
    return ledger


def capped_cut(folder, revision):
    """A retry can finish the last registered plan but cannot commission another."""
    plans = cut_ledger(folder, revision)["plan"]
    return plans[-1] if len(plans) >= LIMIT else None


def cut_edition(folder, revision, subject, digest, *, picture_key=None):
    """Both renderers hold the delivery lock. Persist each accepted result before review."""
    from .storage import canonical, write_atomic
    ledger = cut_ledger(folder, revision)
    before = canonical(ledger)
    versions = ledger[subject]
    if subject == "plan":
        original = digest
        digest = ledger.get("planAliases", {}).get(original, original)
        if picture_key:
            pictures = ledger.setdefault("pictureKeys", {})
            if digest not in versions:
                digest = pictures.get(picture_key, digest)
            pictures[picture_key] = digest
        if digest != original:
            ledger.setdefault("planAliases", {})[original] = digest
    if digest not in versions:
        if len(versions) >= LIMIT:
            raise ValueError("本轮精剪已达到三份有效成果")
        versions.append(digest)
    if canonical(ledger) != before:
        write_atomic(folder / "effective-cuts.json", canonical(ledger))
    return versions.index(digest) + 1

def grid_locked(wb, db, eid, sid, current):
    """Count only returned boards for the named segment since its last director edit."""
    from .specs import grid_dimensions
    from .storage import sha256_bytes
    if not current:
        return False
    def scope(doc):
        return ([x for x in doc.get('segments',[]) if x['id']==sid],
                [x for x in doc.get('shots',[]) if x['segment']==sid])
    boundary = 0
    edits = db.execute("""SELECT c.rowid, v.content, base.content FROM command c
        JOIN version v ON v.id=json_extract(c.result,'$.versionId')
        JOIN artifact a ON a.id=v.artifact_id LEFT JOIN version base ON base.id=v.base_id
        WHERE c.kind='save_manual' AND a.episode_id=? AND a.stage='plan'
        AND NOT EXISTS (SELECT 1 FROM continuous_run cr WHERE cr.episode_id=a.episode_id
            AND substr(c.command_id,1,length(cr.id)+1)=cr.id||':') ORDER BY c.rowid DESC""",(eid,))
    for pos, body, base in edits:
        if scope(json.loads(body)) != scope(json.loads(base or '{}')):
            boundary = pos
            break
    rows = db.execute("""SELECT r.*, b.spec,b.size,v.sha256 FROM image_request r
        JOIN asset_version v ON v.id=r.asset_version_id JOIN image_batch b ON b.id=r.batch_id
        WHERE b.episode_id=? AND r.state='succeeded' AND v.grid=1 AND
        (?=0 OR EXISTS (SELECT 1 FROM command c WHERE c.kind='batch'
           AND json_extract(c.result,'$.batchId')=b.id AND c.rowid>?))""",(eid,boundary,boundary))
    valid=set()
    aspect=wb._kickoff(db,eid)['spec'].get('aspectRatio')
    for r in rows:
        item=json.loads(r['spec'])['items'][wb._original_ordinal(r)-1]
        if item.get('segments')!=[sid] or not item.get('target',{}).get('grid'):
            continue
        try:
            raw=wb.store.read_blob(r['sha256'])
            if sha256_bytes(raw)==r['sha256'] and grid_dimensions(raw,aspect)==tuple(map(int,r['size'].split('x'))):
                valid.add(r['asset_version_id'])
        except (OSError,ValueError):
            continue
    return current in valid and len(valid)>=LIMIT
