"""Persistent recovery conditions; probes run outside database write transactions."""
import json
import re
from datetime import datetime
from . import productfacts, assetretry
from .db import connect, transaction, dumps, new_id
from .errors import Conflict, Rejected, row
from .stressrepairs import adopted
from .continuous_images import cursor_lock
from .images import image_wait_timeout

LIMIT = dict(auth=3, quota=6, transient=3, image_wait=3)
GAP = dict(auth=60, quota=1800, transient=30, image_wait=30)
DEADLINES = dict(auth=3600, transient=3600, image_wait=7200, quota=86400)
INTERRUPTED = ('服务重启时中断', '已收到回包，入库完成前服务中断', '已收到回包，恢复时无法核验')
ENDED_BATCHES = ('completed', 'failed', 'partially_succeeded', 'cancelled')
IMAGE_RECOVERY_GRACE = 30
IMAGE_RECOVERY_RETRIES = 2


def parse_resets(run):
    value = run.get('quota_resets_at')
    if not value:
        return None
    text = str(value).strip()
    if re.fullmatch(r'\d{9,13}', text):
        ts = int(text)
        return ts / 1000.0 if len(text) > 10 else float(ts)
    match = re.fullmatch(r'in (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?', text)
    if match and any(match.groups()):
        base = run.get('ended_at') or run.get('started_at')
        return base + sum(int(n or 0)*unit for n,unit in zip(match.groups(), (3600,60,1))) if base else None
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


class ContinuousRecovery:
    def _recovery_block(self, scope, kind, provider=None, role=None, batchIds=(), resetsAt=None, **ignored):
        if not kind:
            return None
        batches = sorted(set(batchIds or ()))
        if kind == 'auth' and provider and provider.startswith('api:'):
            owner = getattr(self, 'parent', self)
            ignored['keyRevision'] = owner.get_setting('api-key-change:' + provider[4:], 0)
        if kind == 'auth':
            stamp = self._credential_stamp(provider)
            if stamp is not None:
                ignored['credentialStamp'] = stamp
        return dict(id=f'{scope}|{kind}|'+('b:'+','.join(batches) if batches else str(provider or '')),
                    scope=scope, kind=kind, provider=provider, role=role, batchIds=batches,
                    resetsAt=resetsAt, at=self.clock(), lastTry=None, **{k:ignored[k] for k in ('model','effort','keyRevision','credentialStamp') if k in ignored})

    def _continuous_run_role(self, run):
        purpose = run.get('purpose') or run.get('role')
        role = {'revise':'create','parallel':'create','cold_read':'review','comparison':'review','proposal':'expert'}.get(purpose,purpose)
        if not run.get('task_id'):
            return run.get('stage','kickoff'), role
        with connect(self.db_path) as db:
            task = row(db,'SELECT stage,executor_plan FROM task WHERE id=?',run['task_id'])
            if role == 'create':
                from .filmroles import creation_role
                role = creation_role(db, task, purpose, run.get('id'))
        if role=='image_assess' and run.get('manifest_relpath'):
            manifest,_=self.store.load_manifest(run['manifest_relpath'])
            if manifest.get('imageAssessment',{}).get('coarse'):
                role='review'
        if purpose in ('create','parallel','revise') and task['stage'] in ('prompts', 'plan') and run.get('manifest_relpath'):
            manifest, _ = self.store.load_manifest(run['manifest_relpath'])
            role = manifest.get('segmentRepair',{}).get('role',role)
        return task['stage'], role

    def _run_blocks(self, run, scope=None):
        reason = run.get('reason') or run.get('errorClass')
        kind = 'quota' if run.get('status')=='waiting_quota' or reason=='quota' else {
            'authentication':'auth', 'network':'transient', 'empty_response':'transient', 'truncated_response':'transient', 'timeout':'transient', 'interrupted':'transient'}.get(reason)
        stage, role = self._continuous_run_role(run)
        block = self._recovery_block(scope or f'run:{stage}:{role}', kind,
                                     provider=run.get('provider'), role=role, resetsAt=parse_resets(run))
        if block:
            block.update(model=run.get('requested_model',run.get('model')), effort=run.get('requested_effort',run.get('effort')))
        return [block] if block else []

    def _retire_stopped_prompt_repair(self, db, value, cursor):
        # Old writers could turn a JSON parse error into a new scoped rewrite after publication.
        # A stopped real content repair still belongs to the existing resume workflow.
        queue=cursor.get('queue',[])
        if len(queue)!=1 or value['target_stage']!='delivery' or value['mode']=='fix':
            return
        current=adopted(db,value['episode_id'])
        if not current.get('publish') or not current.get('prompts') or current!=cursor.get('base'):
            return
        stopped=db.execute("""SELECT r.base_version_id,t.goal FROM run r JOIN task t ON t.id=r.task_id
            WHERE r.id=? AND t.episode_id=? AND t.stage='prompts' AND r.purpose='revise'
            AND r.status='stopped' AND r.reason='用户停止'""",(queue[0],value['episode_id'])).fetchone()
        if not stopped or stopped['base_version_id']!=current['prompts']:
            return
        history=cursor.get('repairHistory',{}).get('prompts:prompts',[])
        if not history:return
        attempt=history[-1]
        reason=attempt.get('reason','')
        if not reason or not stopped['goal'].startswith(reason+'。'):return
        failed=db.execute("""SELECT r.diagnostic FROM run r JOIN task t ON t.id=r.task_id WHERE r.id=?
            AND t.episode_id=? AND t.stage='prompts' AND r.status='failed' AND r.reason='schema'
            AND r.base_version_id=?""",(attempt.get('runId'),value['episode_id'],current['prompts'])).fetchone()
        if not failed or not failed['diagnostic'] or not reason.endswith('仍未通过：'+failed['diagnostic']):return
        cursor.update(queue=[],runId=None,waitingRun=None,nextRepair=None,promptCandidate=current['prompts'],
                      stage='delivery',phase='verify',judgmentKind=None)
        db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                   (new_id(),value['id'],value['episode_id'],'delivery','decide_skip',queue[0],
                    '已停止由旧版回包格式错误触发的返修，从已采用的提示词继续核验交付。',
                    dumps(dict(promptVersion=current['prompts'],sourceRun=attempt['runId'])),self.clock()))

    def _claim_resume(self, db, cid, auto=None, now=None, expected_hold=None, release_text=None, asset_scope=None):
        value = row(db, 'SELECT * FROM continuous_run WHERE id=?', cid)
        allowed = (auto is None and value['state'] in ('paused','failed')) or (auto is not None and value['state'] in ('running','waiting_external'))
        if asset_scope:
            allowed = value['state'] in ('waiting_external', 'failed') and not value['pause_requested']
        if not allowed or (auto is not None and value['pause_requested']):
            if auto is not None:
                return None
            raise Conflict('当前状态不能继续')
        cursor = json.loads(value['cursor'])
        if cursor.get('expertRuleHold'):
            from .expertrules import obsolete_limit
            item = db.execute("SELECT * FROM expert_rule_item WHERE id=? AND episode_id=?",
                              (cursor['expertRuleHold'], value['episode_id'])).fetchone()
            if obsolete_limit(item) and expected_hold in (None, item['id']):
                cursor.pop('expertRuleHold')
                expected_hold = None
        if cursor.get('expertRuleHold') or expected_hold:
            if auto is not None:
                return None
            if expected_hold != cursor.get('expertRuleHold'):
                raise Conflict('停点已变化，请刷新并核对当前版号')
        if auto is None and value['state']=='paused' and cursor.get('expertRuleHold'):
            from .expertrules import release
            release(db,value['episode_id'],cursor.pop('expertRuleHold'),release_text)
        if hold := cursor.get('productHold'):
            eid = value['episode_id']
            stamp = productfacts.evidence_stamp(db, eid)
            if stamp == hold['evidence']:
                if auto is not None:
                    return None
                # The director released their own pause. The fact is still outstanding.
                db.execute("UPDATE continuous_run SET state='waiting_external',pause_requested=0,reason=?,updated_at=? "
                           "WHERE id=?", (hold['reason'], self.clock(), cid))
                return cid
            cursor.pop('productHold')
        if value['state']=='failed':
            newer = db.execute("SELECT 1 FROM continuous_run WHERE episode_id=? AND id<>? AND (created_at>? OR state IN ('running','paused','waiting_external')) LIMIT 1",
                               (value['episode_id'],cid,value['created_at'])).fetchone()
            if newer:
                raise Conflict('本集已有更新的连续制作，请从最新进度继续')
            if auto is None and cursor.get('unknownExpertRequest'):
                from .mediarequests import pending_request, authorize_retry
                request = cursor.pop('unknownExpertRequest')
                work = self.store.root/request['path']
                if pending_request(work,request['purpose']):
                    authorize_retry(work,request['purpose'])
            if auto is None and cursor.get('stage') == 'assets' and cursor.get('phase') == 'image_review' and (cursor.get('episodeImageReview') or {}).get('invalidRun'):
                cursor.pop('episodeImageReview', None)
                cursor['imageReviewRetry'] = cursor.get('imageReviewRetry', 0) + 1
            if cursor.get('stage')=='prompts':
                from .promptrepairs import retained_writer_notes
                corrected=retained_writer_notes(db,cursor)
                if corrected:
                    cursor.setdefault('ignoredVersions',[]).append(cursor['promptCandidate'])
                    cursor.update(promptCandidate=corrected,queue=[],nextRepair=None)
            # Earlier builds discarded the base on the third repair even when only review dispatch failed.
            # Recover a complete owned draft only from that failed chain. Later director edits take priority below.
            history = cursor.get('repairHistory',{}).get('story:story',[])
            if cursor.get('stage')=='story' and any(attempt.get('method')=='rebuild' and '会话隔离未验证' in attempt.get('reason','') for attempt in history):
                from .storycheck import check_story
                drafts = db.execute("SELECT v.id,v.content,v.source_run_id FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE a.episode_id=? AND a.stage='story' ORDER BY v.display_no DESC",(value['episode_id'],))
                ignored = []
                for draft in drafts:
                    if draft['source_run_id'] not in cursor.get('ownedRuns',[]):break
                    content = json.loads(draft['content'])
                    if not check_story(content) and content.get('title'):
                        cursor['ignoredVersions'] = list(dict.fromkeys(cursor.get('ignoredVersions',[])+ignored))
                        cursor.update(queue=[],nextRepair=None,runId=draft['source_run_id'])
                        break
                    ignored.append(draft['id'])
            cursor.get('repairHistory',{}).pop(str(cursor.get('stage'))+':'+str(cursor.get('stage')),None)
        previous=db.execute('SELECT status,reason FROM run WHERE id=?',(cursor.get('runId'),)).fetchone()
        interrupted=previous and previous['status']!='succeeded'
        if not interrupted and cursor.get('judgmentKind') in ('素材用途接续','引用用途核对') and cursor.get('phase')=='judgment':
            first='prompt-material-v1' not in cursor.get('retiredGates',{})
            cursor.setdefault('retiredGates',{}).setdefault('prompt-material-v1',dict(
                kind=cursor['judgmentKind'],runId=cursor.get('runId'),reason=value['reason'],status='no_longer_required'))
            if first:
                db.execute('INSERT INTO ai_decision(id,episode_id,continuous_id,stage,kind,ref,reason,detail,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                    (new_id(),value['episode_id'],cid,'prompts','decide_skip',cursor.get('promptCandidate'),
                     '旧素材审核门槛不再适用；继承候选和上游采用结论，继续提示词组装与独审',
                     dumps(cursor['retiredGates']['prompt-material-v1']),self.clock()))
            # Keep old receipts and candidate intact; no invented pass result.
            cursor['phase']='draft'
            cursor['judgmentKind']=None
        self._claim_retry_descendants(db,cid,cursor)
        if value['state']=='paused' and not cursor.get('pendingUserChange'):
            self._retire_stopped_prompt_repair(db,value,cursor)
        actual = self._continuous_user_stamp(db,value['episode_id'],cursor['ownedRuns'])
        if actual!=cursor.get('userStamp',actual) or adopted(db,value['episode_id'])!=cursor['base'] or (hold and cursor.get('pendingUserChange')):
            self._continuous_reconcile(db,value['episode_id'],cursor)
        if hold:
            current = adopted(db, value['episode_id']).get('asset_design')
            candidate = current if current and current != hold.get('adopted') else hold['versionId']
            cursor['resumeProductDraft'] = cursor.get('userDrafts', {}).get('asset_design') or candidate
        cursor.update(userStamp=actual, base=adopted(db,value['episode_id']), retried={},
                      resumedAt=self.clock() if now is None else now,
                      # Claude 复查：重启恢复（auto=[]）不是“只认领部分受阻项”，不能把旧受阻条目全部挂起。
                      autoScope=asset_scope or auto or None)
        cursor.pop('resumeAfterRestart',None)
        cursor.pop('pendingBlocks',None)
        if cursor.get('queue') and not cursor.get('pendingUserChange'):
            # A committed fallback takes precedence over re-reading the old failed card.
            # Reconcile director changes and linked retries first.
            from . import effectiveversions
            effectiveversions.recover_asset_handoff(self, db, cid, value['episode_id'], cursor)
        if cursor.get('queue') and not cursor.get('pendingUserChange'):
            # Recheck under the same claim as resume, after reconciling director changes.
            from . import savedreply
            savedreply.queue(self,db,cursor['queue'][0],segmented=True)
        if asset_scope:
            # A director retry is neither a general restart nor an automatic wake.
            cursor.pop('explicitResumeRun', None)
        elif auto is None:
            from .segmentwriting import PROMPT_INPUT_ERROR

            from .continuous import FORMAT_REASONS
            cursor.pop('recheckPromptRun', None)
            head = cursor['queue'][0] if cursor.get('queue') else None
            failed = db.execute("SELECT reason FROM run WHERE id=? AND status='failed'", (head,)).fetchone()
            if failed and (failed[0] or '').split(' → 已重试为 ')[0] in (
                    *FORMAT_REASONS, PROMPT_INPUT_ERROR, '分段独审校验失败', '分段分镜校验失败', '分段提示词校验失败'):
                cursor['recheckPromptRun'] = head
            if cursor.get('queue') and db.execute(
                """SELECT 1 FROM run r JOIN task t ON t.id=r.task_id
                   WHERE r.id=? AND t.stage='plan' AND r.status='failed' AND r.reason='整稿校验失败'""",
                (cursor['queue'][0],),
            ).fetchone():
                cursor['reassemblePlanRun'] = cursor['queue'][0]
            cursor['formatRound']=cursor.get('formatRound',0)+1
            cursor['explicitResumeRun'] = cursor.get('recheckPromptRun') or cursor.get('runId')
            cursor['wakeCounts']={}
            for image in cursor.get('images',{}).values():image['interruptionRetries']=0
            for need in cursor.get('stoppedNeeds') or []:
                if need.get('promptRun'):
                    self._claim_prompt_recheck(db, cid, cursor, need['promptRun'])
            cursor.pop('stoppedNeeds',None)
        else:
            cursor.pop('explicitResumeRun', None)
            counts=cursor.setdefault('wakeCounts',{})
            for b in cursor.get('blocks',[]):
                if b['id'] in auto:
                    if b['scope'].endswith(':format'):
                        cursor['formatRound']=cursor.get('formatRound',0)+1
                    counts[b['id']]=counts.get(b['id'],0)+1
                    b['lastTry']=self.clock() if now is None else now
        db.execute("UPDATE continuous_run SET cursor=?,state='running',choice=NULL,pause_requested=0,reason=NULL,updated_at=? WHERE id=?",
                   (dumps(cursor),self.clock(),cid))
        return cid

    def _claim_prompt_recheck(self, db, cid, cursor, rid):
        """Explicitly retry only the rejected order's last step, once per failed receipt."""
        direct = cursor.get('directRuns', {})
        initial = next((root for root, actual in direct.items() if actual == rid), rid)
        command = db.execute("""SELECT command_id FROM command WHERE command_id GLOB ?
            AND kind='create_task' AND json_extract(result,'$.runId')=?""",
            (cid + ':image-prompt*', initial)).fetchone()
        if not command:
            return
        run = row(db, 'SELECT * FROM run WHERE id=?', direct.get(initial, rid))
        if run['status'] not in ('failed', 'succeeded'):
            return
        slot = self._continuous_retry_slot(cid, run)
        selection = ({k: slot.get(k) for k in ('provider', 'model', 'effort')} if slot else
                     dict(provider=run['provider'], model=run['requested_model'], effort=run['requested_effort']))
        base = command[0].split(':manual-recheck', 1)[0]
        cursor.setdefault('imagePromptRetries', {})[base] = dict(
            runId=run['id'], selection=selection, command=base + ':manual-recheck:' + run['id'])

    def _retire_missing_approval(self, db, item, cursor):
        """Retire only the old expert gate, never create a director decision."""
        why = item["reason"] or ""
        version = f"R{item['number']:02d}"
        history = cursor.get("pauseHistory") or []
        if (item["cid"] != item["run_id"] or item["stage"] != cursor.get("stage")
                or not history or history[-1].get("actor") != "expert"
                or history[-1].get("reason") != item["stop_reason"]
                or cursor.get("pendingUserChange") or cursor.get("runId") not in cursor.get("ownedRuns", [])
                or "releasedByDirector=false" not in why or "releasedEditions=[]" not in why
                or "directorDecisions=[]" not in why or version+"尚无导演放行/采用记录" not in why
                or "项目授权暂停" in why or "商品规格" in why):
            return False
        current = db.execute("""SELECT 1 FROM version v JOIN artifact a ON a.id=v.artifact_id
            JOIN run r ON r.id=v.source_run_id WHERE a.episode_id=? AND a.stage=? AND a.id=?
            AND v.id=? AND v.display_no=? AND r.id=? AND r.status='succeeded' AND v.origin='ai'
            AND a.adopted_version_id IS NULL AND NOT EXISTS
            (SELECT 1 FROM version n WHERE n.artifact_id=a.id AND n.rowid>v.rowid)""",
            (item["episode_id"],item["stage"],item["subject"],item["ref"],item["number"],cursor["runId"])).fetchone()
        if not current or db.execute("""SELECT 1 FROM expert_rule_item WHERE episode_id=? AND id<>?
                AND action='pause' AND released=0""", (item["episode_id"],item["id"])).fetchone():
            return False
        db.execute("UPDATE expert_rule_item SET action='obsolete' WHERE id=?", (item["id"],))
        return True

    def _claim_late_receipts(self, db, now):
        """The original worker exited before its queued task was recovered.

        Claim under the caller's write transaction. Only the normal worker may
        consume the queue, rule on the manuscript and advance the episode.
        """
        from .expertrules import active_hold
        ready = []
        candidates = db.execute("""
            SELECT c.*, r.id AS seed FROM continuous_run c
            JOIN run r ON r.id=json_extract(c.cursor,'$.queue[0]')
            JOIN task t ON t.id=r.task_id AND t.episode_id=c.episode_id
            WHERE c.state='failed' AND c.pause_requested=0 AND c.choice IS NULL
              AND r.id=json_extract(c.cursor,'$.runId')
              AND (r.status='succeeded' OR instr(r.reason,' → 已重试为 ')>0)
              AND NOT EXISTS (SELECT 1 FROM continuous_run n WHERE n.episode_id=c.episode_id
                  AND n.id<>c.id AND (n.rowid>c.rowid OR n.state IN ('running','paused','waiting_external')))
        """).fetchall()
        for record in candidates:
            cursor = json.loads(record['cursor'])
            eid = record['episode_id']
            owned = cursor.get('ownedRuns', [])
            if (record['seed'] not in owned or cursor.get('pendingUserChange')
                    or cursor.get('waitingRun') not in (None,record['seed'])
                    or any(cursor.get(key) is not None for key in
                           ('expertRuleHold','productHold','unknownExpertRequest'))):
                continue
            result = self._completed_queue_head(db,cursor)
            if not result or (result['ended_at'] or 0) <= record['updated_at']:
                continue
            if active_hold(db,eid) or adopted(db,eid) != cursor.get('base'):
                continue
            if self._continuous_user_stamp(db,eid,[*owned,result['id']]) != cursor.get('userStamp'):
                continue
            # Unlike a manual resume, preserve correction rounds and repair history.
            # The next checkpoint reconciles linked attempts under the same owner.
            db.execute("""UPDATE continuous_run SET state='running',reason=NULL,
                          cursor=json_remove(cursor,'$.waitingRun'),updated_at=? WHERE id=?""",
                       (now,record['id']))
            ready.append(record['id'])
        return ready

    def restart_continuous_runs(self):
        ready=[]
        with transaction(self.db_path) as db:
            from .expertrules import active_hold, obsolete_limit, stop_message
            old = db.execute("""SELECT i.*, c.id AS run_id, c.reason AS stop_reason, c.cursor AS saved_cursor FROM continuous_run c
                JOIN expert_rule_item i ON i.id=json_extract(c.cursor,'$.expertRuleHold')
                AND i.episode_id=c.episode_id WHERE c.state='paused' AND i.action='pause' AND i.released=0
                AND NOT EXISTS (SELECT 1 FROM continuous_run n WHERE n.episode_id=c.episode_id AND n.rowid>c.rowid)
                """).fetchall()
            for item in old:
                cursor = json.loads(item['saved_cursor'])
                if item['stop_reason'] != stop_message(item) or 'productHold' in cursor:
                    continue
                if ((obsolete_limit(item) or self._retire_missing_approval(db, item, cursor))
                        and not active_hold(db, item['episode_id'])):
                    db.execute("UPDATE continuous_run SET state='running',pause_requested=0,"
                               "cursor=json_set(json_remove(cursor,'$.expertRuleHold'),'$.resumeAfterRestart',1) WHERE id=?",
                               (item['run_id'],))
            for r in db.execute("SELECT id,cursor FROM continuous_run WHERE state='running' AND pause_requested=0").fetchall():
                if json.loads(r['cursor']).get('resumeAfterRestart') and self._claim_resume(db,r['id'],auto=[]):
                    ready.append(r['id'])
            # A retired 09 merge could fail an ongoing expert run after its writer had already fixed it.
            from .promptrepairs import retained_writer_notes
            failed=db.execute("""SELECT c.id,c.cursor FROM continuous_run c WHERE c.state='failed'
                AND c.pause_requested=0 AND c.mode='full' AND json_extract(c.cursor,'$.stage')='prompts'
                AND NOT EXISTS (SELECT 1 FROM continuous_run n WHERE n.episode_id=c.episode_id AND n.rowid>c.rowid)
                AND NOT EXISTS (SELECT 1 FROM continuous_run n WHERE n.episode_id=c.episode_id
                    AND n.state IN ('running','paused','waiting_external'))""").fetchall()
            for r in failed:
                cursor=json.loads(r['cursor'])
                if retained_writer_notes(db,cursor) and self._claim_resume(db,r['id']):
                    ready.append(r['id'])
            ready.extend(self._claim_late_receipts(db,self.clock()))
        return ready

    def _block_ready(self, b, now, probes, counts):
        kind=b['kind']
        # Exhausted probes slow down; changed external conditions remain recoverable.
        if counts.get(b['id'],0)>=LIMIT[kind] and b.get('lastTry') is not None and now-b['lastTry']<max(60,GAP[kind]):return False
        fresh_quota_reset = (kind=='quota' and b.get('resetsAt') is not None
                             and (b.get('lastTry') is None or b['resetsAt']>b['lastTry']))
        min_gap = 60 if fresh_quota_reset else GAP[kind]
        if b.get('lastTry') is not None and now-b['lastTry']<min_gap:return False
        since=b.get('lastTry') if b.get('lastTry') is not None else b['at']
        if kind=='auth':
            if probes.get('switched',False):
                return True
            provider = b.get('provider')
            if provider == 'antigravity' and probes.get('antigravityCheckedAt', 0) <= since:
                return False
            return probes.get('identity',{}).get(provider) is True
        if kind=='quota':return now>=b['resetsAt'] if b.get('resetsAt') is not None else now-since>=1800
        if kind=='transient':return now-since>=GAP[kind]
        return bool(b.get('batchIds')) and all(probes.get('batches',{}).get(bid,False) for bid in b['batchIds'])

    def _blocked_run_succeeded(self, db, cursor):
        return bool(self._completed_queue_head(db,cursor))

    def _completed_queue_head(self, db, cursor):
        queue = cursor.get('queue') or []
        if not queue:
            return False
        seed = queue[0]
        start = db.execute('SELECT task_id FROM run WHERE id=?', (seed,)).fetchone()
        if not start:
            return False
        runs = [dict(r) for r in db.execute('SELECT id,status,reason,ended_at FROM run WHERE task_id=? ORDER BY created_at,rowid', (start['task_id'],))]
        order = {r['id']: i for i, r in enumerate(runs)}
        if seed not in order:
            return False
        linked = {seed}
        for index, run in enumerate(runs):
            if run['id'] not in linked:
                continue
            linked.update(child for child in (run['reason'] or '').split(' → 已重试为 ')[1:] if order.get(child, -1) > index)
        latest_id = max(linked, key=order.__getitem__)
        latest = runs[order[latest_id]]
        return latest if latest['status'] == 'succeeded' else None

    def _grid_retry_target(self, db, run):
        """A director may replace one exhausted edit, never a pending or returned image."""
        if not run or run["state"] != "failed" or run["pause_requested"]:
            return None
        cursor = run["cursor"] if isinstance(run["cursor"], dict) else json.loads(run["cursor"])
        blocks = cursor.get("blocks") or []
        if (cursor.get("stage") != "plan" or cursor.get("productHold") or cursor.get("unknownExpertRequest")
                or len(blocks) != 1 or blocks[0].get("kind") != "image_wait"
                or cursor.get("pendingUserChange") or cursor.get("expertRuleHold")):
            return None
        block = blocks[0]
        segment = (block.get("scope") or "").removeprefix("need:grid:")
        original = cursor.get("gridArtwork", {}).get(segment, {}).get("versionId")
        if (not original or block.get("scope") != "need:grid:" + segment
                or len(block.get("batchIds", [])) != 1 or original in cursor.get("reviewReplacements", {})):
            return None
        bid = block["batchIds"][0]
        batch = db.execute("""SELECT * FROM image_batch WHERE id=? AND episode_id=? AND operation='edit'
                              AND count=1 AND state='pending_reconcile' AND authorization IS NOT NULL""",
                           (bid, run["episode_id"])).fetchone()
        if not batch:
            return None
        item = json.loads(batch["spec"])["items"][0]
        if (not item.get("target", {}).get("grid") or item.get("segments") != [segment]
                or item.get("inputs", [])[:1] != [original]):
            return None
        requests = db.execute("SELECT * FROM image_request WHERE batch_id=? ORDER BY ordinal", (bid,)).fetchall()
        if len(requests) <= IMAGE_RECOVERY_RETRIES:
            return None
        previous = None
        for req in requests:
            route = json.loads(req["route"] or "{}")
            provider = self.image_providers_map.get(route.get("provider", batch["provider"]))
            lost = getattr(provider, "cannot_retrieve", None)
            if (req["replaces_id"] != previous or req["state"] != "unknown" or not req["ended_at"]
                    or not lost or not lost(req["local_request_id"])):
                return None
            previous = req["id"]
        return dict(segment=segment, requestId=previous)

    def _check_grid_retry(self, db, cid, request_id):
        current = row(db, "SELECT * FROM continuous_run WHERE id=?", cid)
        target = self._grid_retry_target(db, current)
        if not target or target["requestId"] != request_id:
            raise Conflict("九宫格修图状态已变化，请刷新后核对最新请求")
        return current, target["segment"]

    def _claim_grid_retry(self, db, cid, request_id):
        current, segment = self._check_grid_retry(db, cid, request_id)
        cursor = json.loads(current["cursor"])
        self._claim_resume(db, cid)
        req = row(db, "SELECT * FROM image_request WHERE id=?", request_id)
        self._queue_image_replacement(db, current, cursor, req, self.clock(), director_segment=segment)
        return cid

    def _claim_asset_retries(self, db, cid, ids):
        current, selected = assetretry.selected(self, db, cid, ids, IMAGE_RECOVERY_GRACE)
        cursor = json.loads(current['cursor'])
        scope = [item['blockId'] for item in selected]
        self._claim_resume(db, cid, asset_scope=scope)
        for item in selected:
            req = row(db, 'SELECT * FROM image_request WHERE id=?', item['requestId'])
            self._queue_image_replacement(db, current, cursor, req, self.clock(), director_asset=item['key'])
        return cid

    def _queue_image_replacement(self, db, current, cursor, req, now, *, attempt=None, director_segment=None, director_asset=None):
        bid = req["batch_id"]
        n = db.execute("SELECT max(ordinal)+1 FROM image_request WHERE batch_id=?", (bid,)).fetchone()[0]
        nid = new_id()
        db.execute('INSERT INTO image_request(id,batch_id,ordinal,local_request_id,state,replaces_id) VALUES(?,?,?,?,?,?)',
                   (nid, bid, n, f'adw-{bid[:8]}-{n:02d}', 'pending', req['id']))
        db.execute('INSERT INTO asset_need_request SELECT ?,need_id FROM asset_need_request WHERE request_id=?', (nid, req['id']))
        self._batch_state(db, bid)
        detail = dict(originalRequestId=req["id"], replacementRequestId=nid)
        if director_asset:
            reason = "导演授权仅补发一次此张 07 素材图，原请求结果和计费仍未知"
            detail["directorAssetRetry"] = director_asset
        elif director_segment:
            reason = f"导演授权仅补发一次 {director_segment} 九宫格修图，旧请求结果仍未知"
            detail["directorGridRetry"] = director_segment
        else:
            reason = f"已确认原请求结束且未返回图片，安排第 {attempt}/{IMAGE_RECOVERY_RETRIES} 次补发，发送前再次核对"
            detail["recoveryRetry"] = attempt
        db.execute('INSERT INTO ai_decision(id,episode_id,continuous_id,stage,kind,ref,reason,detail,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                   (new_id(), current["episode_id"], current["id"], cursor.get("stage", "assets"),
                    "regenerate_image", bid, reason, dumps(detail), now))

    def _retry_unretrievable_images(self, snapshots, now):
        """Director-authorised replacement, never a claim that the old call did not execute."""
        ready, exhausted = set(), set()
        for snapshot in snapshots:
            with transaction(self.db_path) as db:
                current = row(db, 'SELECT * FROM continuous_run WHERE id=?', snapshot['id'])
                if current['state'] not in ('running', 'waiting_external') or current['pause_requested']:
                    continue
                from .expertrules import active_hold
                if active_hold(db,current['episode_id']):
                    continue
                cursor = json.loads(current['cursor'])
                bids = {bid for b in cursor.get('blocks', []) if b['kind'] == 'image_wait' for bid in b.get('batchIds', [])}
                bids.update(i['pendingBatch'] for i in cursor.get('images', {}).values() if i.get('pendingBatch'))
                bids.update(
                    r[0] for r in db.execute(
                        "SELECT DISTINCT b.id FROM image_batch b JOIN image_request r ON r.batch_id=b.id "
                        "WHERE b.episode_id=? AND r.state='submitted' AND r.id NOT IN "
                        "(SELECT replaces_id FROM image_request WHERE replaces_id IS NOT NULL)",
                        (current['episode_id'],),
                    )
                )
                for bid in bids:
                    batch = db.execute('SELECT * FROM image_batch WHERE id=? AND episode_id=?', (bid, current['episode_id'])).fetchone()
                    if not batch or not batch['authorization'] or batch['state'] == 'cancelled':
                        continue
                    requests = db.execute("SELECT * FROM image_request WHERE batch_id=? AND state='unknown' AND id NOT IN "
                                          "(SELECT replaces_id FROM image_request WHERE replaces_id IS NOT NULL)", (bid,)).fetchall()
                    for req in requests:
                        if req['ended_at'] is None or now - req['ended_at'] < IMAGE_RECOVERY_GRACE:
                            continue
                        if not self._image_retry_confirmed(batch, req):
                            continue
                        ancestor, retries = req, 0
                        while ancestor['replaces_id']:
                            if not assetretry.authorized(db, bid, ancestor['id']):
                                retries += 1
                            ancestor = row(db, 'SELECT * FROM image_request WHERE id=?', ancestor['replaces_id'])
                        if retries >= IMAGE_RECOVERY_RETRIES:
                            exhausted.add(bid)
                            continue
                        self._queue_image_replacement(db, current, cursor, req, now, attempt=retries+1)
                        ready.add(bid)
                    # Old queues can survive a restart. Their former timeout is not proof.
                    queued = db.execute("SELECT p.*,q.id AS replacement_id FROM image_request q JOIN image_request p ON p.id=q.replaces_id "
                                        "WHERE q.batch_id=? AND q.state='pending'", (bid,)).fetchall()
                    if queued:
                        if any(self._image_retry_confirmed(batch, p) or
                               (assetretry.authorized(db, bid, p['replacement_id']) and assetretry.unresolved(self, batch, p))
                               for p in queued):
                            db.execute("UPDATE image_batch SET state='partial' WHERE id=? AND state!='partial'", (bid,))
                            ready.add(bid)
                        else:
                            db.execute("UPDATE image_batch SET state='pending_reconcile' WHERE id=? AND state='partial'", (bid,))
        return ready, exhausted

    def _expire_stalled_image_requests(self, snapshots, now):
        """Expire in-flight submitted image requests that exceed the dynamic median-based wait limit."""
        expired = set()
        for snapshot in snapshots:
            with connect(self.db_path) as db:
                current = row(db, 'SELECT * FROM continuous_run WHERE id=?', snapshot['id'])
                from .expertrules import active_hold
                if (current['state'] not in ('running', 'waiting_external') or current['pause_requested']
                        or active_hold(db,current['episode_id'])):
                    continue
                cursor = json.loads(current['cursor'])
                bids = {bid for b in cursor.get('blocks', []) if b['kind'] == 'image_wait' for bid in b.get('batchIds', [])}
                bids.update(i['pendingBatch'] for i in cursor.get('images', {}).values() if i.get('pendingBatch'))
                bids.update(
                    r[0] for r in db.execute(
                        "SELECT DISTINCT b.id FROM image_batch b JOIN image_request r ON r.batch_id=b.id "
                        "WHERE b.episode_id=? AND r.state='submitted' AND r.id NOT IN "
                        "(SELECT replaces_id FROM image_request WHERE replaces_id IS NOT NULL)",
                        (current['episode_id'],),
                    )
                )
                candidates = []
                for bid in sorted(bids):
                    batch = db.execute('SELECT * FROM image_batch WHERE id=? AND episode_id=?', (bid, current['episode_id'])).fetchone()
                    if not batch or not batch['authorization'] or batch['state'] == 'cancelled':
                        continue
                    reqs = db.execute(
                        "SELECT * FROM image_request WHERE batch_id=? AND state='submitted' AND id NOT IN "
                        "(SELECT replaces_id FROM image_request WHERE replaces_id IS NOT NULL)", (bid,)
                    ).fetchall()
                    for req in reqs:
                        sent = dict(batch, **json.loads(req['route'] or '{}'))
                        limit = image_wait_timeout(db, sent['provider'], sent['operation'])
                        if req['submitted_at'] is not None and now - req['submitted_at'] >= limit:
                            candidates.append((sent, dict(req), limit))
            for batch, req, limit in candidates:
                prov = self.image_providers_map.get(batch['provider'])
                out = None
                if prov is not None:
                    try:
                        out = prov.inspect(req['local_request_id'])
                    except Exception:
                        out = None
                if out and out.state in ('succeeded', 'failed'):
                    ordinal = self._original_ordinal(req)
                    item = json.loads(batch['spec'])['items'][ordinal - 1]
                    self._land(batch['id'], req['id'], out, batch, item)
                    continue
                reason = f'出图等待超过 {int(round(limit))} 秒，仍在核对原请求，确认结束且无图前不会补发'
                with transaction(self.db_path) as db:
                    if db.execute('SELECT 1 FROM image_request WHERE replaces_id=?', (req['id'],)).fetchone():
                        continue
                    changed = db.execute(
                        "UPDATE image_request SET state='unknown', error=?, ended_at=? WHERE id=? AND state='submitted'",
                        (reason, now, req['id']),
                    )
                    if changed.rowcount:
                        self._batch_state(db, batch['id'])
                        expired.add(batch['id'])
        return expired

    def refresh_waiting_antigravity(self):
        """Only timer workers may launch the native check. Never hold a DB lock while it runs."""
        if not self._antigravity_verify_lock.acquire(blocking=False):
            return False
        try:
            now = self.clock()
            with connect(self.db_path) as db:
                waiting = [json.loads(r[0]) for r in db.execute(
                    "SELECT cursor FROM continuous_run WHERE state='waiting_external' AND pause_requested=0")]
            failures = []
            for cursor in waiting:
                if cursor.get('expertRuleHold') or cursor.get('productHold'):
                    continue
                for block in cursor.get('blocks', []):
                    if block['kind'] != 'auth' or block.get('provider') != 'antigravity':
                        continue
                    if (cursor.get('wakeCounts', {}).get(block['id'], 0) >= LIMIT['auth']
                            or now >= block['at'] + DEADLINES['auth']):
                        continue
                    last = block.get('lastTry')
                    if last is None or now - last >= GAP['auth']:
                        failures.append(block['at'] if last is None else last)
            if not failures:
                return False
            status = self.executor_identity('antigravity')
            checked = status.get('checkedAt')
            if checked is not None and (now - checked < GAP['auth'] or
                    (status.get('authenticated') is True and checked > max(failures))):
                return False
            return self._verify_antigravity().get('authenticated') is True
        finally:
            self._antigravity_verify_lock.release()

    def _recovery_probes(self, snapshots, now):
        batches=set()
        providers=set()
        for r in snapshots:
            c=r['cursor']
            for b in c.get('blocks',[]):
                batches.update(b.get('batchIds',[]))
                if b['kind']=='auth':providers.add(b.get('provider'))
            if r['state']=='running':
                batches.update(i['pendingBatch'] for i in c.get('images',{}).values() if i.get('pendingBatch'))
        self._expire_stalled_image_requests(snapshots, now)
        if batches:self.settle_unknown_requests(sorted(batches))
        replacements, exhausted = self._retry_unretrievable_images(snapshots, now)
        identities={}
        agy_checked = 0
        # The probe lock also coalesces timer / POST checks; never held with a DB write lock.
        with self._recovery_probe_lock:
            for provider in providers:
                if provider == 'antigravity':
                    # The native check has its own dated receipt. A second cache can hide
                    # a successful manual verification from the POST recovery pass.
                    try:
                        identity = self.executor_identity(provider)
                    except Exception:
                        identity = {}
                    identities[provider] = identity.get('authenticated')
                    agy_checked = identity.get('checkedAt', 0)
                    continue
                cached=self._recovery_identity_cache.get(provider)
                if not cached or now-cached[0]>=60:
                    try:authenticated=self.executor_identity(provider).get('authenticated')
                    except Exception:authenticated=None
                    cached=(now,authenticated)
                    self._recovery_identity_cache[provider]=cached
                identities[provider]=cached[1]
        ended={}
        with connect(self.db_path) as db:
            for bid in batches:
                batch=db.execute('SELECT state FROM image_batch WHERE id=?',(bid,)).fetchone()
                live=db.execute("SELECT 1 FROM image_request WHERE batch_id=? AND state IN ('submitted','unknown') AND id NOT IN "
                                "(SELECT replaces_id FROM image_request WHERE replaces_id IS NOT NULL)",(bid,)).fetchone()
                ended[bid]=bid in replacements or bool(batch and batch[0] in ENDED_BATCHES and not live)
        return dict(identity=identities,antigravityCheckedAt=agy_checked,batches=ended,imageRetriesExhausted=exhausted)

    def _credential_stamp(self, provider):
        from .storage import sha256_bytes
        if provider in self.executors and provider.startswith('api:'):
            adapter = self.executors[provider]
            key = adapter.key(adapter.config())
        elif provider == "gemini-image-api" and provider in self.image_providers_map:
            try:
                _, key = self.image_providers_map[provider].selected()
            except Rejected:
                return ""
        elif provider == 'openai-image-api' and provider in self.image_providers_map:
            key = self.image_providers_map[provider]._credentials().get('OPENAI_API_KEY')
        else:
            return None
        return sha256_bytes(key.encode())[:16] if key else ''

    def _provider_switched(self, db, r, b):
        role=b.get('role')
        if not role or not b.get('provider'):return False
        if b.get('kind') == 'auth' and 'credentialStamp' in b:
            stamp = self._credential_stamp(b['provider'])
            if stamp and stamp != b['credentialStamp']:
                return True
        if b.get('kind') == 'auth' and b['provider'].startswith('api:'):
            owner = getattr(self, 'parent', self)
            if owner.get_setting('api-key-change:' + b['provider'][4:], 0) > b.get('keyRevision', 0):
                return True
        if role == 'image':
            saved = self.episode_image_channel(r['episode_id'], r['cursor'].get('imageOptions', {}))
            prior = 'codex-native' if b['provider'] == 'codex' else b['provider']
            return bool(saved.get('provider') and (saved['provider'] != prior or
                        'model' in b and saved.get('model') != b['model']))
        c=r['cursor']
        if role=='kickoff':
            plan=self._kickoff_plan(r['episode_id'],c)
            slot=plan.get('expert') or plan.get('create',{})
        elif role in ('image_assess','expert'):
            slot=self.episode_expert(r['episode_id'])
        else:
            plan={**self._kickoff(db,r['episode_id'])['executor_plan'],
                  **self._stage_executors(db,r['episode_id'],b['scope'].split(':')[1] if b['scope'].startswith('run:') else c.get('stage','story'))}
            slot=plan.get(role,{})
        if slot.get('provider'):
            cfg=self.run_connection(slot['provider'],slot.get('model'),slot.get('effort'))
            slot=dict(slot,model=cfg['model'],effort=cfg['effort'])
        if b['kind']=='quota' and slot.get('provider')!=b.get('provider') and self.get_setting('quota_retry_policy')=='same_cli':
            from .filmroles import saved_roles
            if role != 'kickoff' and role not in saved_roles(db,r['episode_id']):
                return False
        return bool(slot.get('provider') and (slot['provider']!=b.get('provider') or
                    'model' in b and any(slot.get(key) != b.get(key) for key in ('model','effort'))))

    def changed_continuous_runs(self, now=None):
        now=self.clock() if now is None else now
        with connect(self.db_path) as db:
            snapshots=[dict(r) for r in db.execute("SELECT * FROM continuous_run WHERE state IN ('running','waiting_external')")]
        for r in snapshots:r['cursor']=json.loads(r['cursor'])
        probes=self._recovery_probes(snapshots,now)
        ready=[]
        with transaction(self.db_path) as db:
            ready.extend(self._claim_late_receipts(db,now))
            for snapshot in snapshots:
                r=dict(row(db,'SELECT * FROM continuous_run WHERE id=?',snapshot['id']))
                cursor=json.loads(r['cursor']);r['cursor']=cursor
                if r['pause_requested']:
                    if r['state']=='waiting_external':
                        db.execute("UPDATE continuous_run SET state='paused',reason='已按你的要求暂停',updated_at=? WHERE id=? AND state='waiting_external' AND pause_requested=1",(now,r['id']))
                    elif r['state']=='running' and snapshot['state']=='running':
                        waiting_images=[cursor.get('images',{}).get(k,{}) for k,w in cursor.get('waits',{}).items() if w.get('running')]
                        text_ids={rid for item in waiting_images for rid in item.get('parkedQueue',[])}
                        if cursor.get('waitingRun'):text_ids.add(cursor['waitingRun'])
                        batch_ids={item['pendingBatch'] for item in waiting_images if item.get('pendingBatch')}
                        if text_ids or batch_ids:
                            text_done=all(not (row_:=db.execute('SELECT status FROM run WHERE id=?',(rid,)).fetchone())
                                          or row_['status'] not in ('queued','running','preparing') for rid in text_ids)
                            batches_done=all(probes['batches'].get(bid) for bid in batch_ids)
                            if text_done and batches_done:
                                db.execute("UPDATE continuous_run SET state='paused',reason='已按你的要求暂停',updated_at=? WHERE id=? AND state='running' AND pause_requested=1",(now,r['id']))
                    continue
                if r['state']=='waiting_external':
                    if cursor.get('blocks')!=snapshot['cursor'].get('blocks'):continue
                    if cursor.get('productHold'):
                        if self._claim_resume(db,r['id'],auto=[],now=now):
                            ready.append(r['id'])
                        continue
                    blocks=cursor.get('blocks',[])
                    if any(b.get('scope','').startswith('run:') for b in blocks) and self._blocked_run_succeeded(db,cursor):
                        if self._claim_resume(db,r['id'],auto=[],now=now):ready.append(r['id'])
                        continue
                    expired=False
                    ids=[]
                    counts=cursor.get('wakeCounts',{})
                    for block in blocks:
                        kind=block['kind']
                        if block['scope'].startswith('local-receipt:'):
                            # Local work does not consume provider probes or correction attempts.
                            delay=min(300,30 * (1 + counts.get(block['id'],0)))
                            if now - (block.get('lastTry') or block['at']) >= delay:
                                ids.append(block['id'])
                            continue
                        past_limit=now>=block['at']+DEADLINES[kind] or counts.get(block['id'],0)>=LIMIT[kind]
                        if block['scope'].endswith(':format'):
                            # Same-error format retries stay bounded unless the provider/model changed.
                            if self._provider_switched(db,r,block):
                                ids.append(block['id'])
                            else:
                                expired=expired or past_limit
                                if not past_limit and self._block_ready(block,now,probes,counts):
                                    ids.append(block['id'])
                            continue
                        expired=expired or past_limit
                        if kind in ('auth','quota','transient') and self._provider_switched(db,r,block):
                            ids.append(block['id'])
                        elif kind == 'image_wait' and self._block_ready(block,now,probes,counts):
                            ids.append(block['id'])
                        elif not past_limit and self._block_ready(block,now,probes,counts):
                            ids.append(block['id'])
                    if ids:
                        if self._claim_resume(db,r['id'],auto=ids,now=now):ready.append(r['id'])
                        continue
                    if any(bid in probes.get('imageRetriesExhausted', ()) for b in blocks for bid in b.get('batchIds', [])):
                        db.execute("UPDATE continuous_run SET state='failed',reason=?,updated_at=? WHERE id=? AND state='waiting_external'",
                                   (f'图片结果无法取回，自动补发 {IMAGE_RECOVERY_RETRIES} 次后仍未取得结果；已保留所有请求记录', now, r['id']))
                        continue
                    if expired or not blocks:
                        reason_text = r['reason'] or ''
                        is_validation = (
                            reason_text.startswith('核对或判断未拿到有效格式回复')
                            or any(b.get('cause') == 'expert_validation' for b in blocks)
                        )
                        is_format = any(b.get('scope', '').endswith(':format') or b.get('cause') == 'format_retry' for b in blocks)
                        final_reason = (
                            '格式补正多次出现相同校验错误，已停止自动空转并保留原请求与回包：' + reason_text
                            if is_format
                            else '局部判断校验多次未通过：' + reason_text
                            if is_validation
                            else '外部服务未能完成请求：' + reason_text
                        )
                        db.execute("UPDATE continuous_run SET state='failed',reason=?,updated_at=? WHERE id=? AND state='waiting_external'",(final_reason,now,r['id']))
                elif r['state']=='running' and snapshot['state']=='running':
                    # Polling and restarts do not extend a live request's first deadline.
                    waiting_images=[cursor.get('images',{}).get(k,{}) for k,w in cursor.get('waits',{}).items() if w.get('running')]
                    text_ids={rid for item in waiting_images for rid in item.get('parkedQueue',[])}
                    if cursor.get('waitingRun'):text_ids.add(cursor['waitingRun'])
                    live=sorted(text_ids | {item['pendingBatch'] for item in waiting_images if item.get('pendingBatch')})
                    if live:
                        previous=cursor.get('liveWaitSince',{})
                        since={key:previous.get(key,now) for key in live}
                        if since!=previous:
                            cursor['liveWaitSince']=since
                            db.execute('UPDATE continuous_run SET cursor=? WHERE id=?',(dumps(cursor),r['id']))
                        overdue=[]
                        for key in live:
                            if now-since[key]<7200:continue
                            if key in text_ids:
                                task=db.execute('SELECT status FROM run WHERE id=?',(key,)).fetchone()
                                if task and task[0] not in ('running','preparing','queued'):continue
                            elif probes['batches'].get(key):continue
                            overdue.append(key)
                        if overdue:
                            db.execute("UPDATE continuous_run SET state='failed',reason=?,updated_at=? WHERE id=? AND state='running'",('外部请求超过时限，保留原请求以核对结果：'+','.join(overdue),now,r['id']))
                            continue
                    if cursor.get('pendingUserChange'):ready.append(r['id']);continue
                    if cursor.get('waitingRun'):
                        waiting=db.execute('SELECT status FROM run WHERE id=?',(cursor['waitingRun'],)).fetchone()
                        if waiting and waiting['status'] not in ('queued','running','preparing'):
                            ready.append(r['id'])
                            continue
                    for key,wait in cursor.get('waits',{}).items():
                        if not wait.get('running'):continue
                        image=cursor.get('images',{}).get(key,{})
                        runs=[db.execute('SELECT status FROM run WHERE id=?',(rid,)).fetchone() for rid in image.get('parkedQueue',[])]
                        if probes['batches'].get(image.get('pendingBatch')) or runs and all(v and v[0] not in ('queued','running') for v in runs):
                            ready.append(r['id']);break
        return ready

    def _continuous_retry_slot(self, cid, run):
        reason=(run.get('reason') or '').split(' → 已重试为 ')[0]
        if run.get('purpose')=='image':
            return {}
        value=self._continuous_record(cid)
        stage, role = self._continuous_run_role(run)
        with connect(self.db_path) as db:
            plan={**self._kickoff(db,value['episode_id'])['executor_plan'],
                  **self._stage_executors(db,value['episode_id'],stage)}
        slot=self.episode_expert(value['episode_id']) if role in ('expert','image_assess') else plan.get(role,{})
        if slot.get('provider'):
            cfg=self.run_connection(slot['provider'],slot.get('model'),slot.get('effort'))
            slot=dict(slot,model=cfg['model'],effort=cfg['effort'])
        if reason=='quota' and slot.get('provider')!=run['provider'] and self.get_setting('quota_retry_policy')=='same_cli':
            return {}
        return dict(provider=slot['provider'],model=slot.get('model'),effort=slot.get('effort'),use_selected_defaults=True) if slot.get('provider') and (slot['provider'] != run['provider'] or slot.get('model') != run.get('requested_model') or slot.get('effort') != run.get('requested_effort')) else {}

    def _restart_retry(self, cid, run):
        if run['status'] not in ('failed','stopped') or run.get('reason') not in INTERRUPTED:return None
        with cursor_lock(cid):
            c=self._continuous_record(cid)['cursor'];counts=c.setdefault('restartRetries',{})
            n=counts.get(run['id'],0)
            if n>=3:return None
            rid=self.retry_run(run['id'],command_id=f"{cid}:restart-retry:{run['id']}")['runId']
            counts[rid]=n+1
            self._continuous_update(cid,cursor=c)
            return rid
