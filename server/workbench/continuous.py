"""Episode-scoped, persistent orchestration; all writing uses ordinary run inputs."""
import json
import re
import logging
from contextvars import ContextVar
from functools import partial

from .db import connect, transaction, dumps, new_id
from .errors import Conflict, Rejected, ExecutorUnavailable, PromptBindingRequired, row
from . import workflow, revisionreview, stressrouting, localrevision, decisions, productfacts, promptbindings, effectiveversions, manuscriptparts
from .quickstart import QuickStartMixin
from .continuous_supplements import ContinuousSupplements
from .continuous_images import ContinuousImages, MaterialWait, cursor_lock
from .continuous_finishing import ContinuousFinishing
from .continuous_judgments import fingerprint
from .continuous_delivery import ContinuousDelivery
from .continuous_fixes import ContinuousFixes
from .storycheck import check_story
from .continuous_recovery import ContinuousRecovery, IMAGE_RECOVERY_GRACE
from . import assetretry, assetintake, corrections
from .stressrepairs import adopted, issue_stage, upstream_basis

STAGES = workflow.ORDER[:6]
PROGRESS = (*workflow.ORDER, 'publish', 'delivery')


def production_position(cursor):
    # The creative stage of the active item can differ from the review gate.
    progress = cursor.get('progressStage') or cursor.get('stage')
    progress = {'assets':'asset_design','package':'delivery'}.get(progress,progress)
    return PROGRESS.index(progress) if progress in PROGRESS else -1


def registration_order(order):
    """Identify a form-only instruction without suppressing a mixed body repair."""
    edit=order.get('localEdit') or {}
    return bool(order.get('stage') in ('asset_design','plan')
                and not any(order.get(k) for k in ('assetIds','segments','manuscriptChange','retryRunId'))
                and (not edit or edit.get('field')==localrevision.NOTES)
                and (edit or order.get('noteKey') or order.get('pendingReminder') or order.get('pendingReminders')))

ACTIVE = ('running','paused','waiting_external')
FORMAT_REASONS = {'schema', '回包两次不符合契约', '已收到回包，未通过入库校验', corrections.EXHAUSTED}


candidate_scope=ContextVar('continuous_candidate',default=None)


class CandidateRejected(Exception):
    """Only the candidate currently being drafted exhausted its format repair."""


class RunWait(Exception):
    """An existing text run is still executing outside this worker."""
    pass


class Halt(Exception):
    pass


class UserChange(Exception):
    """Restart orchestration from reconciled user state, never the old call stack."""
    pass


class ContinuousMixin(ContinuousRecovery, QuickStartMixin, ContinuousSupplements, ContinuousImages, ContinuousFinishing, ContinuousDelivery, ContinuousFixes):
    def standard_goals(self):
        return {stage:workflow.STANDARD_GOALS[stage] for stage in STAGES}

    def _continuous_record(self, cid):
        with connect(self.db_path) as db:
            value = dict(row(db, 'SELECT * FROM continuous_run WHERE id=?', cid))
        for key in ('cursor', 'choice', 'scope'):
            value[key] = json.loads(value[key]) if value[key] else None
        return value

    def _continuous_update(self, cid, **changes):
        with transaction(self.db_path) as db:
            old = row(db, "SELECT state,episode_id,cursor,pause_requested FROM continuous_run WHERE id=?", cid)
            if old['state'] in ('cancelled','failed','done'):
                return
            if old['state'] == 'paused' and json.loads(old['cursor']).get('expertRuleHold'):
                return
            if changes.get('state')=='waiting_external' and old['pause_requested'] and changes.get('pause_requested')!=0:
                reason = changes.get('reason')
                changes['state'] = 'paused'
                changes['reason'] = f'已按你的要求暂停（{reason}）' if reason else '已按你的要求暂停'
            if changes.get("state")=="paused":
                if old["state"] != changes["state"]:
                    cursor = json.loads(old["cursor"])
                    event = dict(state=changes["state"], stage=cursor.get("stage"),
                                 actor="user" if old["pause_requested"] else "system",
                                 reason=changes.get("reason"), at=self.clock())
                    history = cursor.get("pauseHistory", []) + [event]
                    changes["cursor"] = dict(changes.get("cursor", cursor), pauseHistory=history)
            for key, value in changes.items():
                if key not in ('state','cursor','choice','reason','pause_requested'):
                    raise ValueError(key)
                if key in ('cursor','choice') and value is not None:
                    value = dumps(value)
                db.execute(f'UPDATE continuous_run SET {key}=?,updated_at=? WHERE id=?', (value,self.clock(),cid))
            if changes.get('state')=='running':
                # 实测 124：记录本次恢复运行的时刻，状态条显示“本步已用”而不是从创建起的总时长。
                db.execute("UPDATE continuous_run SET cursor=json_set(cursor,'$.resumedAt',?) WHERE id=?",(self.clock(),cid))

    def attention_episodes(self):
        """实测 117：最新一次连续制作停下或等待选择的集，供全局提示使用。"""
        with connect(self.db_path) as db:
            rows=db.execute("""SELECT c.episode_id,c.state,c.reason,c.cursor,c.updated_at,e.display_code,e.title,e.project_id,p.name project_name
                FROM continuous_run c JOIN active_episodes e ON e.id=c.episode_id JOIN project p ON p.id=e.project_id
                WHERE c.rowid IN (SELECT max(rowid) FROM continuous_run GROUP BY episode_id) AND c.state='waiting_external'
                ORDER BY c.updated_at DESC""").fetchall()
        result=[]
        for r in rows:
            cursor=json.loads(r['cursor'] or '{}')
            result.append(dict(episodeId=r['episode_id'],displayCode=r['display_code'],title=r['title'],projectId=r['project_id'],projectName=r['project_name'],
                               state=r['state'],reason=r['reason'] or '',stage=cursor.get('stage'),phase=cursor.get('phase'),updatedAt=r['updated_at']))
        return result

    def continuous_view(self, episode_id):
        from .custommethods import selection
        from .methodpack import method_entries
        with connect(self.db_path) as db:
            ep=self._episode_in(db,episode_id)
            saved=db.execute('SELECT id FROM continuous_run WHERE episode_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1',(episode_id,)).fetchone()
            if not db.execute('SELECT 1 FROM kickoff WHERE episode_id=?',(episode_id,)).fetchone():
                return dict(run=self._continuous_record(saved[0]) if saved else None,methods={},decisions=[dict(r) for r in db.execute('SELECT * FROM ai_decision WHERE continuous_id=?',(saved[0],))] if saved else [],methodNotice='')
            pack,profile=self._episode_method(db,episode_id)
            methods={}
            missing=set()
            for stage in STAGES:
                disabled=self.get_setting(f'method-options:{episode_id}:{stage}',[])
                entries=[e for e in method_entries(pack,stage,profile) if e['name'] not in disabled]
                entries+=[e for e in self._group_inputs(db,episode_id,stage,pack) if e['role']=='method']
                entries+=self._custom_method_entries(db,dict(episode_id=episode_id,project_id=ep['project_id'],stage=stage))
                methods[stage]=[dict(name=e['name'],role=e['role']) for e in entries]
                missing.update(set(selection(db,ep['project_id'],stage))-set(selection(db,episode_id,stage)))
            decisions=[dict(r) for r in db.execute('SELECT * FROM ai_decision WHERE continuous_id=? ORDER BY created_at,rowid',(saved[0],))] if saved else []
        value=self._continuous_record(saved[0]) if saved else None
        asset_retries = []
        if value and value['state'] in ('waiting_external', 'failed'):
            with connect(self.db_path) as db:
                asset_retries = assetretry.targets(self, db, value, IMAGE_RECOVERY_GRACE)
        grid_retry=None
        if value and value['state']=='failed':
            with connect(self.db_path) as db:
                grid_retry=self._grid_retry_target(db,value)
        execution=None
        if value and value['cursor'].get('runId'):
            with connect(self.db_path) as db:
                current=db.execute('SELECT id,task_id,purpose,status,reason,provider,requested_model,reported_model,base_version_id FROM run WHERE id=?',(value['cursor']['runId'],)).fetchone()
                if current:
                    execution=dict(current)
                    execution['canResubmitUnknown'] = bool(self._unknown_resubmission(db, current))
                    if (value['state']=='failed' and value['cursor'].get('phase')=='judgment'
                            and current['status']=='failed' and any(
                                d['kind']=='decide_skip' and d['stage']=='asset_design' and not d['reverted_at']
                                and json.loads(d['detail']).get('failedRun')==current['id'] for d in decisions)):
                        # A pre-upgrade stop can label the failed writer with the next
                        # judgment's title. Correct the view only, not the saved cursor.
                        value['cursor'].update(phase='draft',judgmentKind=None)
                    prog=db.execute('SELECT basis,current_segment,total FROM prompt_segment_progress WHERE run_id=?',(current['id'],)).fetchone()
                    if prog:
                        cur_seg = prog['current_segment'] or ''
                        if cur_seg.startswith('scene:'):
                            saved_count=db.execute("SELECT count(*) FROM prompt_segment_result WHERE task_id=? AND basis=? AND segment LIKE 'scene:%'",(current['task_id'],prog['basis'])).fetchone()[0]
                            execution['segmentProgress']=dict(unit='scene',done=saved_count,total=prog['total'],current=cur_seg[len('scene:'):])
                        else:
                            saved_count=db.execute('SELECT count(*) FROM prompt_segment_result WHERE task_id=? AND basis=?',(current['task_id'],prog['basis'])).fetchone()[0]
                            execution['segmentProgress']=dict(unit='segment',done=saved_count,total=prog['total'],current=cur_seg)
                            from .generationids import for_run
                            labels=for_run(self,db,current)
                            if cur_seg in labels:
                                execution['segmentProgress']['displayId']=labels[cur_seg]
        image_progress=None
        if value and value['cursor'].get('phase')=='images':
            with connect(self.db_path) as db:
                counts=db.execute("""SELECT count(*) total,count(adopted_version_id) adopted FROM asset_need
                    WHERE episode_id=? AND removed=0 AND decision IS NOT 'text_only'""",(episode_id,)).fetchone()
                requests=db.execute("""SELECT b.provider,b.model,r.state,count(*) n FROM image_batch b
                    JOIN image_request r ON r.batch_id=b.id WHERE b.episode_id=?
                    GROUP BY b.provider,b.model,r.state ORDER BY max(b.created_at) DESC""",(episode_id,))
                failure=db.execute("""SELECT r.ordinal,r.replaces_id,r.error,b.spec FROM image_request r
                    JOIN image_batch b ON b.id=r.batch_id
                    WHERE b.episode_id=? AND r.state IN ('failed','unknown') AND r.error IS NOT NULL
                    ORDER BY coalesce(r.ended_at,r.submitted_at,b.created_at) DESC LIMIT 1""",(episode_id,)).fetchone()
                latest_error=None
                if failure:
                    ordinal=self._original_ordinal(failure)
                    item=json.loads(failure['spec'])['items'][ordinal-1]
                    latest_error=dict(title=(item.get('target') or {}).get('name'),error=failure['error'])
                image_progress=dict(counts,requests=[dict(r) for r in requests],latestError=latest_error)
                if value['mode']=='full':
                    value['cursor']['progress']=dict(current=counts['adopted'],total=counts['total'])
        return dict(run=value,execution=execution,gridRetry=grid_retry,assetRetries=asset_retries,imageProgress=image_progress,methods=methods,decisions=decisions,expert=self.episode_expert(episode_id),issues=self.material_issues(episode_id),methodNotice=f'本项目有 {len(missing)} 份方法本集尚未采用，将按本集现有方法运行' if missing else '')

    def start_continuous_precheck(self, episode_id, target_stage='stress', command_id=None, image_options=None):
        if target_stage not in ('stress','delivery'): raise Rejected('请选择故事审查或图文交付')
        with connect(self.db_path) as db:
            self._kickoff(db,episode_id)
            if db.execute("SELECT 1 FROM continuous_run WHERE episode_id=? AND state NOT IN ('done','cancelled','failed')",(episode_id,)).fetchone(): raise Conflict('本集已有连续制作，请从当前进度继续')
            if db.execute("SELECT 1 FROM run r JOIN task t ON t.id=r.task_id WHERE t.episode_id=? AND r.status IN ('queued','running')",(episode_id,)).fetchone(): raise Conflict('本集有正在执行的任务，结束后再开始')

    def start_continuous(self, episode_id, target_stage='stress', command_id=None, image_options=None):
        if target_stage not in ('stress','delivery'):
            raise Rejected('请选择故事审查或图文交付')
        with transaction(self.db_path) as db:
            self._kickoff(db,episode_id)
            def create():
                if db.execute("SELECT 1 FROM continuous_run WHERE episode_id=? AND state NOT IN ('done','cancelled','failed')",(episode_id,)).fetchone():
                    raise Conflict('本集已有连续制作，请从当前进度继续')
                if db.execute("SELECT 1 FROM run r JOIN task t ON t.id=r.task_id WHERE t.episode_id=? AND r.status IN ('queued','running')",(episode_id,)).fetchone():
                    raise Conflict('本集有正在执行的任务，结束后再开始')
                previous = db.execute("SELECT id,state,mode,target_stage FROM continuous_run WHERE episode_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",(episode_id,)).fetchone()
                if previous and previous['state']=='failed' and previous['mode']=='full' and previous['target_stage']==target_stage and not image_options:
                    return dict(continuousId=self._claim_resume(db,previous['id']))
                cid=new_id()
                cursor=dict(roleProtocol=1,stressRouting=1,imageOptions=image_options or {},enableDirections=True,base=adopted(db,episode_id),attempts={},rounds={},stressReports=0,queue=[],ownedRuns=[],userStamp=self._continuous_user_stamp(db,episode_id,[]))
                db.execute('INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,choice,pause_requested,created_at,updated_at) VALUES(?,?,?,?,?,NULL,NULL,0,?,?)',(cid,episode_id,target_stage,'running',dumps(cursor),self.clock(),self.clock()))
                return dict(continuousId=cid)
            result=self._command(db,command_id,'start_continuous',[episode_id,target_stage,image_options],create)
        return self._advance_continuous(result['continuousId'])

    def pause_continuous(self, continuous_id):
        with transaction(self.db_path) as db:
            db.execute("UPDATE continuous_run SET pause_requested=1,state=CASE WHEN state='waiting_external' THEN 'paused' ELSE state END,reason=CASE WHEN state='waiting_external' THEN '已按你的要求暂停' ELSE reason END,updated_at=? WHERE id=? AND state IN ('waiting_external','running')",(self.clock(),continuous_id))
        return self._continuous_record(continuous_id)

    def cancel_continuous(self, continuous_id):
        self._continuous_update(continuous_id,state='cancelled',pause_requested=1,reason='已结束连续制作，稿件保留')
        record = self._continuous_record(continuous_id)
        eid = record['episode_id']
        deliveries = []
        with transaction(self.db_path) as db:
            start = db.execute("SELECT delivery FROM film_start WHERE episode_id=?", (eid,)).fetchone()
            if start:
                db.execute("UPDATE film_start SET state='已结束',error='' WHERE episode_id=?", (eid,))
                if start["delivery"]:
                    deliveries.append(start["delivery"])
            if record["cursor"].get("deliveryId"):
                deliveries.append(record["cursor"]["deliveryId"])
            all_ids = [r[0] for r in db.execute("SELECT id FROM delivery WHERE episode_id=?", (eid,)).fetchall()]
        from .videoqueue import VideoQueue
        queue = VideoQueue(self.store.root,self.credentials)
        if (queue.root / "queue.sqlite").is_file() and all_ids:
            with queue.db() as qdb:
                marks = ",".join("?" * len(all_ids))
                for tbl in ("job", "soundtrack", "episode_control"):
                    deliveries.extend(
                        r[0]
                        for r in qdb.execute(
                            f"SELECT DISTINCT delivery FROM {tbl} WHERE delivery IN ({marks})",
                            all_ids,
                        ).fetchall()
                    )
        for did in dict.fromkeys(deliveries):
            queue.end(did)
        return record

    def expert_release_instruction(self, episode_id, expected_hold, text):
        from . import expertrules
        from .executors.base import ExecRequest
        from .mediarequests import request_lock, run_call
        from .storage import canonical, write_atomic
        with connect(self.db_path) as db:
            hold=expertrules.active_hold(db,episode_id)
            if not hold or hold['id']!=expected_hold:
                raise Conflict('停点已变化，请刷新后核对当前成果')
            material=expertrules.context(db,episode_id,hold['stage'],ref=hold['ref'])
            material.update(stopped=expertrules.identity(hold),reason=hold['reason'],directorMessage=text)
        if text.strip().rstrip('。！') in ('放行这版','放行当前版本','同意放行'):
            return dict(release=True)
        slot=self.episode_expert(episode_id)
        conn=self.run_connection(slot['provider'],slot.get('model'),slot.get('effort'))
        folder=self.store.root/'runs'/'expert-rules'/expected_hold/'director'/fingerprint(material)
        folder.mkdir(parents=True,exist_ok=True)
        schema=dict(type='object',additionalProperties=False,properties=dict(release=dict(type='boolean')),required=['release'])
        with request_lock(folder,'director_release',wait=True):
            result_path=folder/'result.json'
            if result_path.is_file():
                return json.loads(result_path.read_bytes())
            work=folder/'work'
            work.mkdir(exist_ok=True)
            write_atomic(folder/'input.json',canonical(material))
            prompt='判断导演这句话是否明确、无条件同意从显示的当前停点继续。询问、假设、否定、要求先修改或指向其他成果，均保留停点。只返回 release 布尔值。'
            req=ExecRequest('director-'+folder.name[:16],'director_release','draft',prompt+'\n'+dumps(material),schema,
                            'ephemeral',work,conn.get('model'),conn.get('effort'),connection=conn)
            result,_=run_call(self.executors[slot['provider']],req)
            answer=result.structured
            if not isinstance(answer,dict) or type(answer.get('release')) is not bool:
                raise Rejected('专家未能确认导演的意思，当前成果继续暂停')
            write_atomic(result_path,canonical(answer))
            return answer

    def resume_continuous_precheck(self, continuous_id, command_id=None, expected_hold=None, release_text=None, retry_image_request=None, retry_asset_requests=None,
                                  expected_run_id=None):
        if retry_asset_requests is not None:
            if retry_image_request is not None or expected_hold or release_text:
                raise Conflict("请单独提交 07 素材补发")
            with connect(self.db_path) as db:
                assetretry.selected(self, db, continuous_id, retry_asset_requests, IMAGE_RECOVERY_GRACE)
        elif retry_image_request is not None:
            with connect(self.db_path) as db:
                self._check_grid_retry(db,continuous_id,retry_image_request)

    def resume_continuous(self, continuous_id, command_id=None, expected_hold=None, release_text=None, retry_image_request=None, retry_asset_requests=None,
                                  expected_run_id=None):
        with transaction(self.db_path) as db:
            if retry_asset_requests is not None:
                if retry_image_request is not None or expected_hold or release_text:
                    raise Conflict("请单独提交 07 素材补发")
                payload = [continuous_id, 'assets', retry_asset_requests]
                if self._existing_command(db, command_id, 'resume_continuous', payload):
                    return self._continuous_record(continuous_id)
                result = self._command(db, command_id, 'resume_continuous', payload, lambda: dict(
                    continuousId=self._claim_asset_retries(db, continuous_id, retry_asset_requests)))
            elif retry_image_request is not None:
                payload=[continuous_id,'grid',retry_image_request]
                if self._existing_command(db,command_id,'resume_continuous',payload):
                    return self._continuous_record(continuous_id)
                result=self._command(db,command_id,'resume_continuous',payload,
                                     lambda:dict(continuousId=self._claim_grid_retry(db,continuous_id,retry_image_request)))
            else:
                payload = [continuous_id, expected_hold] if expected_hold else continuous_id
                if expected_run_id:
                    # A second tab showing the old failure may never authorize the next failed run.
                    cursor = json.loads(row(db, 'SELECT cursor FROM continuous_run WHERE id=?', continuous_id)['cursor'])
                    if cursor.get('runId') != expected_run_id:
                        return self._continuous_record(continuous_id)
                if self._existing_command(db, command_id, 'resume_continuous', payload):
                    return self._continuous_record(continuous_id)
                result=self._command(db,command_id,'resume_continuous',payload,
                                     lambda:dict(continuousId=self._claim_resume(db,continuous_id,expected_hold=expected_hold,release_text=release_text)))
        return self._advance_continuous(result['continuousId'])

    def _continuous_changed(self, db, eid, stage=None):
        for value in db.execute("SELECT * FROM continuous_run WHERE episode_id=? AND state IN ('running','waiting_external')", (eid,)).fetchall():
            cursor=json.loads(value['cursor'])
            if cursor.get('productHold') and value['state'] == 'waiting_external':
                # Record edits for reconciliation; only a changed product basis may wake the expert.
                cursor['pendingUserChange'] = True
                db.execute('UPDATE continuous_run SET cursor=? WHERE id=?', (dumps(cursor),value['id']))
                continue
            cursor['publishOnlyChange']=(stage=='publish' and
                                       (not cursor.get('pendingUserChange') or cursor.get('publishOnlyChange',False)))
            cursor['pendingUserChange']=True
            if value['pause_requested']:
                if value['state']=='waiting_external':
                    db.execute("UPDATE continuous_run SET state='paused',choice=NULL,reason='已按你的要求暂停',cursor=?,updated_at=? WHERE id=?", (dumps(cursor),self.clock(),value['id']))
                else:
                    db.execute("UPDATE continuous_run SET cursor=?,updated_at=? WHERE id=?", (dumps(cursor),self.clock(),value['id']))
            else:
                db.execute("UPDATE continuous_run SET state='running',choice=NULL,reason=NULL,cursor=?,updated_at=? WHERE id=?", (dumps(cursor),self.clock(),value['id']))

    def _continuous_reconcile(self, db, eid, cursor):
        for rid in cursor.get('queue',[]):
            status=db.execute('SELECT status FROM run WHERE id=?',(rid,)).fetchone()
            if status and status[0]=='queued': self._finish(rid,'stopped',reason='用户修改后从实际状态接续',db=db)
        publish_only=cursor.pop('publishOnlyChange',False) and cursor.get('pendingUserChange')
        current=adopted(db,eid)
        if not publish_only and any(current.get(k)!=cursor.get('base',{}).get(k) for k in ('plan','prompts')):
            cursor.update(promptCandidate=None,finishingReceipt=None,promptRepairHistory={})
        cursor.update(queue=[],planId=None,stressRouting=1,stressReports=0,rounds={},externalDrafts=True,userDrafts={})
        cursor.pop('pendingAssetRelease',None)
        cursor.pop('waitingRun',None)
        if (cursor.get('nextRepair') or {}).get('stage')=='stress':
            cursor['nextRepair']=None
        cursor.pop('stressFinalBasis',None)
        cursor['ignoredVersions']=[r['id'] for r in db.execute('SELECT v.* FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE a.episode_id=?',(eid,)) if r['source_run_id'] in cursor['ownedRuns']]
        for r in db.execute('SELECT v.*,a.stage,a.adopted_version_id FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE a.episode_id=? ORDER BY v.display_no',(eid,)):
            adopted_no=db.execute('SELECT display_no FROM version WHERE id=?',(r['adopted_version_id'],)).fetchone()
            if r['source_run_id'] not in cursor['ownedRuns'] and r['id'] not in cursor.get('ownedVersions',[]) and r['display_no']>(adopted_no[0] if adopted_no else 0): cursor['userDrafts'][r['stage']]=r['id']
        cursor.update(pendingUserChange=False,userStamp=self._continuous_user_stamp(db,eid,cursor['ownedRuns']),base=adopted(db,eid),retried={})

    def _expert_repair_step(self,cid):
        """A rejected production decision creates a scoped revision, not a user checkpoint."""
        run=self._continuous_record(cid);c=run['cursor'];r=c.get('nextRepair')
        if not r:return
        stage=r['stage'];eid=run['episode_id']
        selected=c.get('userDrafts',{}).get(stage)
        base_id=r.get('baseVersionId')
        if selected and base_id and selected!=base_id:
            # A later numbered draft may belong to an abandoned sibling branch.
            # Keep valid repairs made *on top of* the director's selected draft.
            with transaction(self.db_path) as db:
                c=json.loads(row(db,'SELECT cursor FROM continuous_run WHERE id=?',cid)['cursor'])
                if c.get('nextRepair')!=r or c.get('userDrafts',{}).get(stage)!=selected:
                    raise UserChange()
                lineage=db.execute("""WITH RECURSIVE parents(id,base_id) AS (
                    SELECT id,base_id FROM version WHERE id=?
                    UNION SELECT v.id,v.base_id FROM version v JOIN parents p ON p.base_id=v.id
                ) SELECT 1 FROM parents WHERE id=?""",(base_id,selected)).fetchone()
                if not lineage:
                    obsolete=set()
                    for rid in c.get('queue',[]):
                        job=db.execute('SELECT r.status,r.base_version_id,t.stage FROM run r JOIN task t ON t.id=r.task_id WHERE r.id=?',(rid,)).fetchone()
                        if job and job['stage']==stage and job['base_version_id']==base_id:
                            obsolete.add(rid)
                            if job['status']=='queued':
                                self._finish(rid,'stopped',reason='导演已更新底稿',db=db)
                    c.update(nextRepair=None,conflictRecovery=None,queue=[rid for rid in c['queue'] if rid not in obsolete])
                    for key in ('runId','waitingRun'):
                        if c.get(key) in obsolete:c[key]=None
                    c.setdefault('recoveredDrafts',{})[stage]=dict(version=selected,edit=r.get('localEdit'))
                    db.execute('UPDATE continuous_run SET cursor=?,updated_at=? WHERE id=?',(dumps(c),self.clock(),cid))
                    return
        # Old cursors can contain a storage conflict incorrectly queued as a creative repair.
        # Keep completed drafts and real expert rulings; only cancel this system-generated instruction.
        if r['reason'].startswith('同一基版多次发生写入冲突：') and not r.get('repairDecision'):
            self._continuous_cursor(cid,nextRepair=None,conflictRecovery=None)
            return
        # Old cursors dispatched image-assessment, space-lock format, or identity-baseline binding failures as manuscript repairs.
        if not r.get('repairDecision') and (
            r['reason'].startswith('图片评估格式重试后仍不合格：')
            or (stage=='asset_design' and r['reason']=='角色状态设计已变化，请刷新后对图核对')
            or r['reason'] == '空间锁定选图回复格式不合格'
            or r['reason'].startswith('待复核：')
            or any(token in r['reason'] for token in ('固定角色不匹配现行角色基准', '两个角色不能共用同一张身份原图', '当前项目资料中没有这条记录', '本集目标时长要求严格超过'))
        ):
            self._continuous_cursor(cid,nextRepair=None)
            return
        # Older cursors dispatched exhausted format retries as manuscript repairs.
        if r['reason'].startswith('本轮已') and '仍未通过：' in r['reason'] and not r.get('repairDecision'):
            with connect(self.db_path) as db:
                failed=db.execute('SELECT reason,diagnostic FROM run WHERE id=?',(c.get('runId'),)).fetchone()
            if (failed and failed['reason'] in FORMAT_REASONS and
                    r['reason'].partition('仍未通过：')[2]==(failed['diagnostic'] or failed['reason'])):
                self._continuous_cursor(cid,stage=stage,phase='draft',queue=[c['runId']],nextRepair=None)
                self._continuous_execute(cid)
                return
        art=self._continuous_art(eid,stage)
        mode=r.get('method','patch')
        valid_ids={v['id'] for v in (art['versions'] if art else [])}
        requested_base=r.get('baseVersionId')
        if requested_base and requested_base not in valid_ids:
            requested_base=None
        base=requested_base or (art['versions'][-1]['id'] if art and art['versions'] else None)
        # A restart can land between saving the third checklist and recording the
        # expert's reminders. Replay the order's saved receipts before adopting it.
        edit_field = r['localEdit'].get('field') if isinstance(r.get('localEdit'), dict) else None
        mixed_cards = (stage == 'asset_design'
                       and (r.get('assetIds') or edit_field == 'assets' or r.get('bodyCompletedVersion'))
                       and (r.get('pendingReminders') or r.get('pendingReminder') or edit_field == localrevision.NOTES))
        if not mixed_cards and self._release_effective_manuscript(cid, art, candidate=base):
            return
        scene_edits = []
        registration_basis = r.get('registrationBasis')
        if registration_basis:
            with connect(self.db_path) as db:
                stale = registration_basis != localrevision.registration_basis(db,eid,stage)
            if stale:
                self._continuous_cursor(cid,nextRepair=None)
                if base != art['adopted_version_id']:
                    self._continuous_adopt(cid,stage,base)
                return
        if stage in ('asset_design','plan') and base and r.get('repairDecision'):
            with connect(self.db_path) as db:
                original=r.get('originalBaseVersionId') or base
                saved=db.execute("SELECT detail FROM ai_decision WHERE id=? AND episode_id=? AND ref=? AND reverted_at IS NULL",
                                 (r['repairDecision'],eid,original)).fetchone()
                registration_basis=json.loads(saved[0]).get('registrationBasis') if saved else None
                outdated=registration_basis and registration_basis!=localrevision.registration_basis(db,eid,stage)
            if outdated:
                self._continuous_cursor(cid,nextRepair=None)
                if base!=art['adopted_version_id']:
                    self._continuous_adopt(cid,stage,base)
                return
        if stage == 'plan' and base and r.get('repairDecision'):
            from .planwriting import estimated_retime
            with connect(self.db_path) as db:
                order = db.execute("SELECT reason,detail FROM ai_decision WHERE id=? AND ref=? AND reverted_at IS NULL",
                                   (r['repairDecision'], base)).fetchone()
            if order:
                detail = json.loads(order['detail'])
                scene_edits = detail.get('sceneNoteEdits') or []
                mixed = scene_edits or any(detail.get(k) for k in ('referenceOps', 'localEdit', 'reminderEdits', 'wholeSegments'))
                if not mixed and estimated_retime(order['reason'], detail.get('shotFields'), detail.get('segmentFields')):
                    self._continuous_log(cid, stage, 'decide_skip', base, '文字估时或非整秒要求，保留原镜长',
                                         dict(orderId=r['repairDecision']))
                    self._continuous_cursor(cid, nextRepair=None)
                    return
        if r.get('noteKey') and base:
            # Never replay a registration gate. A real change to the source or
            # a conflicting reply needs a fresh look at the named evidence only.
            if r['reason'].startswith(('返修依据已变化，请按当前稿重新核对：','制作提醒登记冲突，交专家重新派工：')):
                base=localrevision.route_note(self,cid,stage,base,r['noteKey'],r['reason'])
            self._continuous_cursor(cid,nextRepair=None)
            if base != art['adopted_version_id']:
                self._continuous_adopt(cid,stage,base)
            return
        if stage=='stress' and base and not r.get('repairDecision'):
            self._continuous_cursor(cid,nextRepair=None)
            self._continuous_adopt(cid,stage,base)
            return
        if stage=='stress' and r.get('repairDecision'):
            with connect(self.db_path) as db:
                order=row(db,"SELECT detail FROM ai_decision WHERE id=? AND ref=? AND stage='stress'",r['repairDecision'],base)
            detail=json.loads(order['detail'])
            if not detail.get('reportProtocol'):
                self._continuous_cursor(cid,nextRepair=None)
                self._continuous_adopt(cid,stage,base)
                return
            r=dict(r,reason=r['reason']+'。只订正 06 报告字段：'+dumps(detail['reportFields']))
            report=next(v for v in art['versions'] if v['id']==base)
            vid=stressrouting.correct_report_fields(self,cid,report,r,detail['reportFields'],
                                                    retelling_scenes=detail.get('retellingScenes'))
            self._continuous_cursor(cid,nextRepair=None)
            self._continuous_adopt(cid,stage,vid)
            return
        if stage=='publish' and r.get('repairDecision'):
            from . import publishreview
            with connect(self.db_path) as db:
                order=db.execute("SELECT detail FROM ai_decision WHERE id=? AND stage='publish' AND kind='expert_judgment'",
                                 (r['repairDecision'],)).fetchone()
            if order and json.loads(order['detail']).get('publishReviewProtocol') != publishreview.PROTOCOL:
                # Rejudge a legacy order under the publication boundary before
                # dispatching any writer. Keep the latest completed draft.
                self._continuous_cursor(cid,nextRepair=None,stage='publish',phase='judgment')
                self._continuous_adopt(cid,'publish',art['versions'][-1]['id'])
                return
        reference_order=None
        if stage=='plan' and r.get('repairDecision'):
            with connect(self.db_path) as db:
                record=db.execute('SELECT detail FROM ai_decision WHERE id=?',(r['repairDecision'],)).fetchone()
                reference_order=json.loads(record[0]) if record else None
            if reference_order and reference_order.get('referenceOps') and not reference_order.get('manuscriptChange',True):
                from . import referenceops
                try:
                    referenceops.apply(self,cid,base,r['repairDecision'])
                except (Conflict,Rejected):
                    base=self._continuous_art(eid,'plan')['adopted_version_id'] or base
                    self._continuous_reference_after_writing(cid,base,r['repairDecision'],text_revised=False)
                ref_reminders = list(r.get('pendingReminders') or [])
                if r.get('pendingReminder') and r['pendingReminder'] not in ref_reminders:
                    ref_reminders.append(r['pendingReminder'])
                if (r.get('localEdit') or {}).get('field')==localrevision.NOTES and r['localEdit'] not in ref_reminders:
                    ref_reminders.append(r['localEdit'])
                version = base
                confirmed = scene_edits or [rem for rem in ref_reminders if rem.get('expectedResponse')]
                if confirmed:
                    version = localrevision.register_confirmed(self,cid,art,base,confirmed,
                                      per_scene=bool(scene_edits),expected_basis=registration_basis)
                for rem in ref_reminders:
                    if not rem.get('expectedResponse') and not scene_edits:
                        version=localrevision.route_note(self,cid,'plan',version,rem['id'],r['reason'],rem.get('whereIds'))
                self._continuous_cursor(cid,nextRepair=None,stage='plan',phase='reference_acceptance')
                self._continuous_adopt(cid,'plan',version)
                self._continuous_cursor(cid,finishingReceipt=None,promptCandidate=None)
                return
        directions={'patch':'只修复被指出的字段或引用，保留其余原稿。',
                    'simplify':'换用更简单可拍的方案表达同一事件，减少非必要动作及依赖。',
                    'rebuild':'基于当前版本逐项修复仍未解决的问题，保留其他字段和已经通过的内容。'}
        form_only=registration_order(r)
        if mode=='guided' and not r.get('retryRunId') and not form_only:
            material=dict(stage=stage,problem=r['reason'],version=base,
                          previousMethods=r.get('previousMethods',[]))
            guidance,_=self._continuous_bounded_json(cid,'校验返修处理',base or stage,
                '常规修法尚未解决这条实际校验错误。给写稿人一项可执行的改法，保留已通过的内容。'
                'reply 返回 {"instruction":"对应错误和改法"}。',material,
                lambda a: [] if isinstance(a,dict) and isinstance(a.get('instruction'),str) and a['instruction'].strip() else ['缺少实际改法'],stage=stage)
            r=dict(r,reason=r['reason']+'。专家指定改法：'+guidance['instruction'])
        directions['expert']=directions['guided']='执行本轮指定的改法，只修对应问题。'
        # Binding images and locating the affected segments may suspend the run.
        # Keep the original instruction and base until the writing step takes over.
        prepare_prompts = stage == 'prompts' and not r.get('retryRunId')
        keep_order=(form_only or prepare_prompts or (stage in ('stress','asset_design','plan') and r.get('repairDecision'))
                    or (stage=='asset_design' and len(r.get('assetIds') or []) > 1))
        self._continuous_cursor(cid,stage=stage,phase='repair',
                                nextRepair=dict(c['nextRepair'],baseVersionId=base) if keep_order else None)
        if r.get('retryRunId'):
            failed=r['retryRunId']
            with connect(self.db_path) as db:
                failed_run=dict(row(db,'SELECT * FROM run WHERE id=?',failed))
            retry=self.retry_run(failed,**self._continuous_retry_slot(cid,failed_run),command_id=f'{cid}:segment-repair:{failed}')
            self._continuous_execute(cid,retry['runId'])
            return
        if stage=='prompts' and base:
            if c.get('stage') != stage:
                self._continuous_cursor(cid,stage=stage,phase='repair')
            if not r.get('notesOnly'):
                promptbindings.check_current(self,cid,eid,segments=r.get('segments'))
            saved_order = self._continuous_record(cid)['cursor'].get('nextRepair') or r
            scope=set(saved_order.get('segments') or ([] if r.get('notesOnly') else self._prompt_problem_segments(cid,base,r['reason'])))
            version=self._continuous_prompt_revision(cid,base,scope,r['reason'],**({'notes_only':True} if r.get('notesOnly') else {}))
            self._continuous_adopt(cid,stage,version)
            self._continuous_cursor(cid,nextRepair=None,finishingReceipt=None,promptCandidate=version)
            return
        plan_segments=None
        effective_local_edit=r.get("localEdit")
        pending_reminder=r.get("pendingReminder")
        pending_reminders=list(r.get("pendingReminders") or [])
        if pending_reminder and pending_reminder not in pending_reminders:
            pending_reminders.append(pending_reminder)
        asset_ids=list(dict.fromkeys(a for a in (r.get("assetIds") or []) if isinstance(a,str) and a.strip()))
        original_base=r.get("originalBaseVersionId") or base
        if stage=='plan' and base:
            from .planwriting import revision_plan_segments
            base_plan=self._continuous_version(base)
            is_note_only = bool(
                (effective_local_edit and effective_local_edit.get('field') == localrevision.NOTES or pending_reminders)
                and not r.get('segments')
            )
            scoped=r.get('segments') or ([] if (is_note_only or r.get('repairDecision')) else revision_plan_segments(base_plan,r['reason']))
            # Mixed revision guard: never downgrade to reminder-only localEdit when body segments are specified.
            if (effective_local_edit and effective_local_edit.get('field') == localrevision.NOTES
                    and r.get('segments')):
                if effective_local_edit not in pending_reminders:
                    pending_reminders.append(effective_local_edit)
                effective_local_edit = None
            total_segs=len(base_plan.get('segments',[])) if isinstance(base_plan,dict) else 0
            if scoped and total_segs and not (effective_local_edit and effective_local_edit.get('field') == localrevision.NOTES):
                plan_segments=scoped
        if stage=='asset_design' and asset_ids and effective_local_edit and effective_local_edit.get('field') == localrevision.NOTES:
            if effective_local_edit not in pending_reminders:
                pending_reminders.append(effective_local_edit)
            effective_local_edit = None
        if stage=='asset_design' and len(asset_ids) == 1 and not effective_local_edit:
            effective_local_edit = dict(field='assets', id=asset_ids[0])
        pure_multi_reminders = bool(
            pending_reminders and stage in ('asset_design', 'plan')
            and not effective_local_edit and not asset_ids and not plan_segments
        )
        registrations = list(pending_reminders)
        if effective_local_edit and effective_local_edit.get('field') == localrevision.NOTES:
            registrations.insert(0, effective_local_edit)
        if (stage in ('asset_design','plan') and registrations and not asset_ids and not plan_segments and
                (not effective_local_edit or effective_local_edit.get('field') == localrevision.NOTES)):
            version = base
            confirmed = [edit for edit in registrations if edit.get('expectedResponse')]
            if scene_edits:
                # The local edit is only the first entry of the full per-scene decision.
                version = localrevision.register_confirmed(self, cid, art, version, scene_edits, per_scene=True, expected_basis=registration_basis)
            elif confirmed:
                version = localrevision.register_confirmed(self, cid, art, version, confirmed, expected_basis=registration_basis)
            for edit in registrations:
                if not edit.get('expectedResponse'):
                    version = localrevision.route_note(self, cid, stage, version, edit['id'], r['reason'],
                                                       edit.get('whereIds'))
            if version != art['adopted_version_id']:
                self._continuous_adopt(cid, stage, version, registration_only=not r.get('needsManuscriptDecision'))
            self._continuous_cursor(cid, nextRepair=None)
            return
        if r.get('bodyCompletedVersion') and pending_reminders:
            # Resume directly at the reminder step without rewriting already-completed body segments/cards.
            version = r['bodyCompletedVersion']
        elif pure_multi_reminders:
            version = base
        elif stage == 'asset_design' and len(asset_ids) > 1:
            completed_cards = list(r.get('completedAssetIds') or [])
            version = base
            for card_id in asset_ids:
                if card_id in completed_cards:
                    continue
                card_job = self._continuous_create(
                    cid, stage,
                    directions[mode] + f'保留其余素材卡不变，仅按要求修订素材卡 {card_id}。具体问题：' + r['reason'],
                    base=version, format_repair=True, repair_decision=r.get("repairDecision"),
                    local_edit=dict(field='assets', id=card_id),
                )
                version = self._written_candidate(card_job)
                completed_cards.append(card_id)
                extra = {'bodyCompletedVersion': version} if pending_reminders and len(completed_cards) == len(asset_ids) else {}
                self._continuous_cursor(cid, nextRepair=dict(
                    r, originalBaseVersionId=original_base, baseVersionId=version,
                    completedAssetIds=completed_cards, assetIds=asset_ids, pendingReminders=pending_reminders, **extra,
                ))
        else:
            job=self._continuous_create(cid,stage,
                directions[mode]+'保留已定角色、事件因果和导演要求。具体问题：'+r['reason'],
                base=base,format_repair=True,plan_segments=plan_segments,repair_decision=r.get("repairDecision"),local_edit=effective_local_edit)
            version=self._written_candidate(job)
            if pending_reminders:
                self._continuous_cursor(cid, nextRepair=dict(r, originalBaseVersionId=original_base, baseVersionId=version,
                                                             bodyCompletedVersion=version,
                                                             localEdit=effective_local_edit, pendingReminders=pending_reminders))
        if pending_reminders:
            completed_reminders = list(r.get('completedReminderIds') or [])
            completed_items = list(r.get('completedReminderItems') or [])
            orig_doc = None
            try:
                if original_base:
                    orig_doc = self._continuous_version(original_base)
            except Exception:
                orig_doc = None
            for rem in pending_reminders:
                token=localrevision.digest(rem)
                if token in completed_items or (not completed_items and rem.get('id') in completed_reminders
                       and sum(x.get('id')==rem.get('id') for x in pending_reminders)==1):
                    continue
                curr_doc = None
                try:
                    if version:
                        curr_doc = self._continuous_version(version)
                except Exception:
                    curr_doc = None
                rem_scope = rem if pure_multi_reminders else localrevision.merge_untouched_reminder_where_ids(stage, orig_doc, curr_doc, rem)
                if rem_scope.get('expectedResponse'):
                    version = localrevision.register_confirmed(self, cid, art, version, [rem_scope], expected_basis=registration_basis)
                else:
                    version = localrevision.route_note(self, cid, stage, version, rem_scope['id'], r['reason'],
                                                       rem_scope.get('whereIds'))
                completed_reminders.append(rem_scope['id'])
                completed_items.append(token)
                self._continuous_cursor(cid, nextRepair=dict(
                    r, originalBaseVersionId=original_base, baseVersionId=version,
                    bodyCompletedVersion=version, pendingReminders=pending_reminders,
                    completedReminderIds=completed_reminders, completedReminderItems=completed_items,
                ))
        if keep_order and stage in ('asset_design','plan'):
            self._continuous_cursor(cid,nextRepair=None)
        if reference_order and reference_order.get('referenceOps'):
            self._continuous_reference_after_writing(cid,version,r['repairDecision'])
        self._continuous_adopt(cid,stage,version)
        if stage!='publish':
            self._continuous_cursor(cid,finishingReceipt=None,promptCandidate=None)

    def _continuous_problem(self,cid,reason,blocks=None,*,stage=None,repair_base=None,segments=None,retry_run=None,notes_only=False,allow_content_repair=True,expert_revision=False,repair_decision=None,local_edit=None,note_key=None,pending_reminder=None,pending_reminders=None,asset_ids=None):
        with cursor_lock(cid):
            value=self._continuous_record(cid)
            if value['state']!='running':raise Halt()
            if value['pause_requested']:
                self._continuous_update(cid,state='paused',reason=f'已按你的要求暂停（{reason}）' if reason else '已按你的要求暂停')
                raise Halt()
            cursor=value['cursor']; external=[b for b in blocks or [] if b]
            if external:
                if stage and (stage not in PROGRESS or PROGRESS.index(stage)>=production_position(cursor)):
                    cursor['stage']=stage
                # Persist the wait and its deadline atomically; a restart cannot lose the probe.
                prior={b['id']:b for b in cursor.get('blocks',[])}
                for block in external:
                    old=prior.get(block['id'],{})
                    block.update(at=old.get('at',block['at']),lastTry=old.get('lastTry'))
                cursor.update(blocks=external,autoScope=None,wakeCounts={b['id']:cursor.get('wakeCounts',{}).get(b['id'],0) for b in external})
                self._continuous_update(cid,state='waiting_external',reason=reason,cursor=cursor)
                raise Halt()
            stage=stage or cursor.get('stage')
            progress=production_position(cursor)
            if repair_base:
                with connect(self.db_path) as db:
                    owner=db.execute("SELECT a.stage FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE v.id=?",(repair_base,)).fetchone()
                if owner:
                    stage=owner['stage']
            stage={'assets':'asset_design','package':'delivery'}.get(stage,stage)
            if (value.get('mode')!='fix' and stage in PROGRESS and PROGRESS.index(stage)<progress):
                stage=PROGRESS[progress]
                repair_base=None
                if segments and stage in ('plan','prompts'):
                    board=self._continuous_art(value['episode_id'],'plan')
                    current=next((v['content'] for v in board['versions'] if v['id']==board['adopted_version_id']),{})
                    valid={s['id'] for s in current.get('segments',[])}
                    segments=[sid for sid in segments if sid in valid]
                else:
                    segments=None
                retry_run=None
                repair_decision=local_edit=note_key=pending_reminder=pending_reminders=asset_ids=None
                expert_revision=False
            if stage:
                cursor['stage']=stage
            phase=cursor.get('judgmentKind') if cursor.get('phase')=='judgment' else stage
            if expert_revision:phase='采用决定'
            key=str(stage)+':'+str(phase)
            if not expert_revision and stage=='prompts' and segments:key+=':'+dumps(sorted(set(segments)))
            history=cursor.setdefault('repairHistory',{})
            attempts=history.setdefault(key,[])
            if allow_content_repair and stage in (*workflow.ORDER, 'publish'):
                used={attempt['method'] for attempt in attempts}
                method='expert' if expert_revision else ('guided' if used else 'patch')
                register_only = bool(stage in ('asset_design','plan') and not segments and not asset_ids and
                        (note_key or (local_edit or {}).get('field')==localrevision.NOTES or
                         (not local_edit and (pending_reminder or pending_reminders))))
                if not register_only:
                    attempts.append(dict(method=method,reason=reason,runId=cursor.get('runId')))
                    cursor['formatRound']=cursor.get('formatRound',0)+1
                cursor.update(nextRepair=dict(stage=stage,reason=reason,method=method),queue=[])
                if method=='guided':cursor['nextRepair']['previousMethods']=[a['reason'] for a in attempts[-4:-1]]
                if note_key:cursor['nextRepair']['noteKey']=note_key
                if local_edit:cursor['nextRepair']['localEdit']=local_edit
                if pending_reminder:cursor['nextRepair']['pendingReminder']=pending_reminder
                if pending_reminders:cursor['nextRepair']['pendingReminders']=list(pending_reminders)
                if asset_ids:cursor['nextRepair']['assetIds']=list(asset_ids)
                if repair_decision:cursor['nextRepair']['repairDecision']=repair_decision
                if notes_only:cursor['nextRepair']['notesOnly']=True
                if retry_run:cursor['nextRepair']['retryRunId']=retry_run
                if repair_base:cursor['nextRepair']['baseVersionId']=repair_base
                if segments:cursor['nextRepair']['segments']=segments
                self._continuous_update(cid,cursor=cursor,reason=reason)
                raise UserChange()
            if not allow_content_repair:
                from . import assetnoteexpert
                block=self._recovery_block(f'judgment:{stage}:{phase}','transient',role='expert')
                if phase == '单条制作提醒核对':block['cause']='expert_validation'
                prior={b['id']:b for b in cursor.get('blocks',[])}
                old=prior.get(block['id'],{})
                block.update(at=old.get('at',block['at']),lastTry=old.get('lastTry'))
                remaining = cursor.get('queue', []) if phase == assetnoteexpert.MAP_KIND else []
                cursor.update(queue=remaining,formatRound=cursor.get('formatRound',0)+1,blocks=[block],autoScope=None,
                              wakeCounts={block['id']:cursor.get('wakeCounts',{}).get(block['id'],0)})
                if (cursor.get('nextRepair') or {}).get('stage') != 'prompts':
                    cursor.pop('nextRepair',None)
                self._continuous_update(cid,state='waiting_external',reason='核对或判断未拿到有效格式回复，等待自动重试（不派发内容返修）：'+reason,cursor=cursor,choice=None)
            else:
                self._continuous_update(cid,state='failed',reason='无法产出通过校验的阶段稿：'+reason,cursor=cursor,choice=None)
        raise Halt()

    def _continuous_user_stamp(self, db, eid, owned):
        internal={vid for record in db.execute("SELECT cursor FROM continuous_run WHERE episode_id=?",(eid,)) for vid in json.loads(record[0]).get("ownedVersions",[])}
        return [r["id"] for r in db.execute("SELECT v.id,v.source_run_id FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE a.episode_id=? ORDER BY v.created_at,v.rowid",(eid,)) if r["source_run_id"] not in owned and r["id"] not in internal]

    def _retry_origin(self, db, cid, run_id):
        command=db.execute("SELECT command_id FROM command WHERE kind='retry_run' AND json_extract(result,'$.runId')=?",(run_id,)).fetchone()
        run=row(db,'SELECT task_id FROM run WHERE id=?',run_id)
        parent=next((r['id'] for r in db.execute('SELECT id,reason FROM run WHERE task_id=? ORDER BY created_at,rowid',(run['task_id'],))
                     if run_id in (r['reason'] or '').split(' → 已重试为 ')[1:]),None)
        if not parent:return None
        name=command['command_id'] if command else ''
        prefix=f'{cid}:format-switch:'
        if name.startswith(prefix):
            round_text,_,source=name[len(prefix):].partition(':')
            if round_text.isdigit() and source==parent:return ('format-switch',int(round_text),parent)
        if name in (f'{cid}:retry:{parent}',f'{cid}:restart-retry:{parent}',f'{cid}:segment-repair:{parent}'):
            return ('auto',None,parent)
        return ('manual',None,parent)

    def _claim_retry_descendants(self, db, cid, cursor):
        """Claim only linked attempts, before external-version detection; repair lost receipts."""
        before=dumps(cursor)
        seeds=set(cursor.get('ownedRuns',[])+cursor.get('queue',[])+list(cursor.get('directRuns',{}).values()))
        seeds.update(r for r in (cursor.get('runId'),cursor.get('waitingRun')) if r)
        latest={}; tasks={}
        owned=cursor.setdefault('ownedRuns',[])
        episode=row(db,'SELECT episode_id FROM continuous_run WHERE id=?',cid)['episode_id']
        switches={json.loads(r['result'])['runId']:r['command_id'][len(f'{cid}:format-switch:'):].split(':',1)
                  for r in db.execute("SELECT command_id,result FROM command WHERE kind='retry_run' AND command_id GLOB ?",(f'{cid}:format-switch:*',))}
        processed=set()
        for seed in seeds:
            start=db.execute('SELECT task_id FROM run WHERE id=?',(seed,)).fetchone()
            if not start:continue
            task_id=start['task_id']
            if task_id not in tasks:
                tasks[task_id]=[dict(r) for r in db.execute('SELECT * FROM run WHERE task_id=? ORDER BY created_at,rowid',(task_id,))]
            runs=tasks[task_id]; order={r['id']:i for i,r in enumerate(runs)}
            linked={seed}
            for index,run in enumerate(runs):
                if run['id'] not in linked:continue
                linked.update(child for child in (run['reason'] or '').split(' → 已重试为 ')[1:] if order.get(child,-1)>index)
            latest[seed]=max(linked,key=order.__getitem__)
            for run in runs:
                if run['id'] not in linked:continue
                if run['id'] not in owned:owned.append(run['id'])
                if run['id'] in processed:continue
                processed.add(run['id'])
                origin=switches.get(run['id'])
                if not origin or len(origin)!=2 or not origin[0].isdigit():continue
                parent=next((r for r in runs if r['id']==origin[1]),None)
                if not parent:continue
                detail=dict(round=int(origin[0]),**{'from':parent['provider'],'to':run['provider']},
                            reason=(parent['reason'] or '').split(' → 已重试为 ')[0],diagnostic=parent['diagnostic'],parentRun=parent['id'])
                cursor.setdefault('formatSwitches',{})[run['id']]=detail
                if not db.execute("SELECT 1 FROM ai_decision WHERE continuous_id=? AND kind='retry_executor' AND ref=?",(cid,run['id'])).fetchone():
                    stage=row(db,'SELECT stage FROM task WHERE id=?',task_id)['stage']
                    action_text = f"使用当前模型修正回包（{run['provider']}）" if parent['provider'] == run['provider'] else f"回包未通过格式或契约校验，换 {run['provider']} 重试"
                    db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                               (new_id(),cid,episode,stage,'retry_executor',run['id'],
                                action_text,dumps(detail),self.clock()))
        cursor['queue']=list(dict.fromkeys(latest.get(r,r) for r in cursor.get('queue',[])))
        for key in ('runId','waitingRun'):
            if cursor.get(key):cursor[key]=latest.get(cursor[key],cursor[key])
        if cursor.get('directRuns'):
            cursor['directRuns']={key:latest.get(r,r) for key,r in cursor['directRuns'].items()}
        if cursor.get('progressStage') == 'prompts' and cursor.get('stage') == 'plan':
            if cursor.get('judgmentKind') == '商品镜头复核':
                # Retain the original task and receipt as history. A stopped 08
                # placement check has no executable work once 09 owns the candidate.
                for key, receipt in cursor.get('judgmentReceipts', {}).items():
                    if not key.startswith('商品镜头复核:'):
                        continue
                    for attempt in receipt.get('attempts', []):
                        for rid in {attempt.get('runId'), attempt.get('actualRunId')} - {None}:
                            if not db.execute("SELECT 1 FROM run WHERE id=? AND status='stopped'", (rid,)).fetchone():
                                continue
                            cursor['queue'] = [r for r in cursor['queue'] if r != rid]
                            for field in ('runId', 'waitingRun'):
                                if cursor.get(field) == rid:
                                    cursor[field] = None
                cursor.update(phase='draft', judgmentKind=None)
            cursor.update(stage='prompts', stageStartedAt=self.clock())
        return dumps(cursor)!=before

    def _format_retry(self, cid, run, cursor):
        with connect(self.db_path) as db:
            ancestor=run['id']; switched=None; switched_from=None; visited=set()
            while ancestor not in visited:
                visited.add(ancestor)
                origin=self._retry_origin(db,cid,ancestor)
                if not origin or origin[0]=='manual':break
                if origin[0]=='format-switch':
                    if origin[1]==cursor.get('formatRound',0):
                        switched=ancestor
                        switched_from=row(db,'SELECT provider FROM run WHERE id=?',origin[2])['provider']
                    break
                ancestor=origin[2]
            stage=row(db,'SELECT stage FROM task WHERE id=?',run['task_id'])['stage']
        reason=run.get('diagnostic') or (run.get('reason') or '').split(' → 已重试为 ')[0]
        if switched:
            verb='重试过一次' if switched_from==run['provider'] else '换过一次执行器'
            if candidate_scope.get()==cid:raise CandidateRejected(reason)
            stage,role=self._continuous_run_role(run)
            block=self._recovery_block(f'run:{stage}:{role}:format','transient',provider=run['provider'],
                                       role=role,model=run['requested_model'],effort=run['requested_effort'])
            block['cause']='format_retry'
            block['failureFingerprint']=fingerprint([stage,run.get('base_version_id'),(run.get('reason') or '').split(' → 已重试为 ')[0],reason])
            self._continuous_problem(cid,f"本轮已{verb}（{run['provider']}），将核对原任务进度：{reason}",stage=stage,blocks=[block])
        return self.retry_run(run['id'], command_id=f"{cid}:format-switch:{cursor.get('formatRound',0)}:{run['id']}")['runId']

    def _continuous_checkpoint(self, cid):
        changed=False
        with cursor_lock(cid), transaction(self.db_path) as db:
            value=dict(row(db,'SELECT * FROM continuous_run WHERE id=?',cid))
            cursor=json.loads(value['cursor']); value['cursor']=cursor
            for key in ('choice','scope'):
                value[key]=json.loads(value[key]) if value[key] else None
            if value['state']!='running':raise Halt()
            if not value['pause_requested']:
                claimed=self._claim_retry_descendants(db,cid,cursor)
                migrated=stressrouting.recover_legacy(self,db,value,cursor)
                if 'progressStage' not in cursor and value.get('mode')!='fix':
                    reached=[production_position(cursor)]
                    reached.extend(PROGRESS.index(r[0]) for r in db.execute(
                        "SELECT DISTINCT stage FROM ai_decision WHERE continuous_id=? AND kind IN ('adopt','expert_judgment')",(cid,)) if r[0] in PROGRESS)
                    if cursor.get('finishingReceipt'):reached.append(PROGRESS.index('prompts'))
                    if max(reached)>=0:
                        cursor['progressStage']=PROGRESS[max(reached)]
                        migrated=True
                current=adopted(db,value['episode_id'])
                stamp=self._continuous_user_stamp(db,value['episode_id'],cursor['ownedRuns'])
                changed=bool(cursor.get('pendingUserChange') or stamp!=cursor.get('userStamp',stamp) or current!=cursor.get('base',current))
                if changed:
                    self._continuous_reconcile(db,value['episode_id'],cursor)
                    db.execute('UPDATE continuous_run SET cursor=?,choice=NULL WHERE id=?',(dumps(cursor),cid))
                elif claimed or migrated:
                    db.execute('UPDATE continuous_run SET cursor=? WHERE id=?',(dumps(cursor),cid))
        if value['pause_requested']:
            self._continuous_update(cid,state='paused',reason='已按你的要求暂停')
            raise Halt()
        if changed:raise UserChange()
        from . import expertrules
        with connect(self.db_path) as db:
            hold = expertrules.active_hold(db,value['episode_id'])
        if hold:
            self._expert_rule_stop(cid,dict(hold))
        return value

    def _expert_rule_result(self, cid, stage, subject, ref, label, *, number=None, material_need=False):
        from . import expertrules
        with transaction(self.db_path) as db:
            eid = row(db, 'SELECT episode_id FROM continuous_run WHERE id=?', cid)['episode_id']
            if stage in ('assets','plan'):
                item = expertrules.image_result(db,eid,stage,subject,ref,label,cid)
            else:
                item = expertrules.register(db,eid,stage,subject,ref,label,number=number,cid=cid)
        self._expert_rule_inspect(cid, item, material_need=material_need)

    def _expert_rule_stop(self,cid,hold):
        from . import expertrules
        with cursor_lock(cid), transaction(self.db_path) as db:
            run = row(db,'SELECT state,episode_id,cursor FROM continuous_run WHERE id=?',cid)
            if run['state'] not in ('running','paused','waiting_external'):
                raise Halt()
            current = expertrules.active_hold(db,run['episode_id'])
            if not current:
                return
            cursor = json.loads(run['cursor'])
            if cursor.get('expertRuleHold') != current['id']:
                cursor['expertRuleHold'] = current['id']
                reason = expertrules.stop_message(current)
                now = self.clock()
                cursor.setdefault('pauseHistory',[]).append(dict(state='paused',stage=current['stage'],actor='expert',reason=reason,at=now))
                db.execute("UPDATE continuous_run SET state='paused',pause_requested=1,cursor=?,reason=?,updated_at=? WHERE id=?",
                           (dumps(cursor),reason,now,cid))
        raise Halt()

    def _expert_rule_inspect(self,cid,item,*,material_need=False):
        from . import expertrules
        from .videoreview import MediaCallError, MediaSubmissionUnknown
        def selection():
            slot=self.episode_expert(item['episode_id'])
            conn=self.run_connection(slot['provider'],slot.get('model'),slot.get('effort'))
            return self.executors[slot['provider']],dict(slot,**{k:conn[k] for k in ('model','effort') if k in conn}),conn
        try:
            hold=expertrules.inspect_item(self.store.root,item,selection)
        except MediaSubmissionUnknown as exc:
            work = getattr(exc,'rule_workdir',None)
            if work:
                self._continuous_cursor(cid,unknownExpertRequest=dict(path=str(work.relative_to(self.store.root)),purpose='expert_rule'))
            self._continuous_update(cid,state='failed',reason=str(exc))
            raise Halt() from exc
        except (MediaCallError,OSError,ValueError) as exc:
            if material_need and item['number']<9:
                raise MaterialWait(str(exc),kind='transient',role='expert') from exc
            self._continuous_problem(cid,str(exc),blocks=[self._recovery_block('expert-rule:'+item['id'],'transient',role='expert')])
        if hold:
            self._expert_rule_stop(cid,hold)

    def _continuous_log(self, cid, stage, kind, ref, reason, detail, *, once=False):
        value=self._continuous_record(cid)
        with transaction(self.db_path) as db:
            if once:
                prior=db.execute("SELECT id FROM ai_decision WHERE continuous_id=? AND stage=? AND kind=? "
                                 "AND ref=? AND reason=? AND detail=? AND reverted_at IS NULL LIMIT 1",
                                 (cid,stage,kind,ref,reason,dumps(detail))).fetchone()
                if prior:
                    return prior['id']
            ident=new_id()
            db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',(ident,cid,value['episode_id'],stage,kind,ref,reason,dumps(detail),self.clock()))
            return ident

    def _continuous_cursor(self,cid,**values):
        with cursor_lock(cid):
            cursor=self._continuous_record(cid)['cursor']
            if 'stage' in values and values['stage']!=cursor.get('stage'):
                values={**values,'stageStartedAt':self.clock()}   # 实测 124：阶段开始时刻
            if values.get('stage') in PROGRESS:
                pos=max(production_position(cursor),PROGRESS.index(values['stage']))
                cursor['progressStage']=PROGRESS[pos]
            cursor.update(values)
            self._continuous_update(cid,cursor=cursor)
            return cursor

    def _resume_queued_registration(self,cid,run,manifest):
        """Retire an unsent legacy form task and persist its verified order atomically."""
        rid=run['id']
        stage=run['task_stage']
        edit=manifest['localEdit']
        with transaction(self.db_path) as db:
            state=row(db,'SELECT * FROM continuous_run WHERE id=?',cid)
            cursor=json.loads(state['cursor'])
            if (state['state']!='running' or state['pause_requested'] or cursor.get('pendingUserChange')
                    or cursor.get('queue',[])[:1]!=[rid] or cursor.get('nextRepair')
                    or row(db,'SELECT status FROM run WHERE id=?',rid)['status']!='queued'):
                raise UserChange()
            task=row(db,'SELECT * FROM task WHERE id=?',run['task_id'])
            art=row(db,'SELECT * FROM artifact WHERE id=?',task['artifact_id'])
            base=run['base_version_id']
            order=None
            if edit.get('expectedResponse') and all(k in manifest for k in ('localBasis','localHead','localAdopted')):
                try:
                    base=localrevision.head_for_reply(self,db,task,manifest)
                    content=json.loads(self._version_of(db,base,art['id'])['content'])
                    localrevision.verify_material(self,db,task,manifest,content)
                except Conflict:
                    base=(cursor.get('userDrafts') or {}).get(stage) or art['adopted_version_id']
                else:
                    order=dict(stage=stage,method='patch',reason='沿用已确认的制作提醒',baseVersionId=base,
                               localEdit=edit,needsManuscriptDecision=base!=art['adopted_version_id'],
                               registrationBasis=localrevision.registration_basis(db,state['episode_id'],stage))
            if not order and base and base!=art['adopted_version_id']:
                # No authority to apply the old form. Submit only the actual
                # candidate to its normal stage decision, never to a writer.
                order=dict(stage=stage,method='patch',reason='沿用正文核对当前要求',baseVersionId=base,noteKey=edit['id'])
            self._finish(rid,'stopped',reason='旧版登记任务已转入本地接续',db=db)
            cursor.update(queue=cursor['queue'][1:],runId=None,waitingRun=None,nextRepair=order)
            db.execute('UPDATE continuous_run SET cursor=?,updated_at=? WHERE id=?',(dumps(cursor),self.clock(),cid))
        raise UserChange()

    def _continuous_execute(self,cid,rid=None,*,only_requested=False):
        from . import savedreply
        local_rechecks = set()
        requested_run = rid
        cursor=self._continuous_record(cid)['cursor']
        if rid:
            queued=cursor.get('queue',[])
            cursor['queue']=list(dict.fromkeys([rid,*queued] if only_requested else [*queued,rid]))
            self._continuous_update(cid,cursor=cursor)
        while self._continuous_record(cid)['cursor'].get('queue'):
            value=self._continuous_checkpoint(cid)
            cursor=value['cursor']; rid=cursor['queue'][0]
            cursor['runId']=rid
            if rid not in cursor['ownedRuns']: cursor['ownedRuns'].append(rid)
            self._continuous_update(cid,cursor=cursor)
            with connect(self.db_path) as db:
                run=dict(row(db,'SELECT r.*,t.stage AS task_stage,t.goal AS task_goal FROM run r JOIN task t ON t.id=r.task_id WHERE r.id=?',rid))
            if (
                run['task_stage'] == 'asset_design'
                and run['purpose'] in ('create', 'revise')
                and run['status'] == 'queued'
                and any(tok in (run.get('task_goal') or '') for tok in ('具体问题：图片评估格式重试后仍不合格：', '具体问题：空间锁定选图回复格式不合格'))
            ):
                with transaction(self.db_path) as db:
                    self._finish(rid, 'stopped', reason='旧版图片评估格式错误误派的素材改稿任务已取消，沿用当前已采用版本继续', db=db)
                self._continuous_cursor(cid, queue=[item for item in cursor['queue'] if item != rid], runId=None)
                continue
            if run['status']=='queued' and run['purpose'] in ('create','revise','parallel'):
                manifest,_=self.store.load_manifest(run['manifest_relpath'])
                if effectiveversions.writes_manuscript(manifest):
                    art=self._continuous_art(value['episode_id'],run['task_stage'])
                    if self._release_effective_manuscript(cid,art,queued=rid):
                        raise UserChange()
            if (production_position(cursor)==PROGRESS.index('plan') and run['task_stage']=='plan'
                    and run['purpose']=='revise' and run['base_version_id']
                    and run['status'] in ('queued','failed','stopped')):
                manifest,_=self.store.load_manifest(run['manifest_relpath'])
                if run['task_goal'].startswith('按结构错误修正：') and not any(
                        manifest.get(k) for k in ('planSegments','manuscriptScope','localEdit','locateManuscript','contextProfile','stageDialogue')):
                    # Obsolete format jobs did not record what to write. Re-evaluate the candidate
                    # against today's adopted report/script instead of retrying the frozen packet.
                    if run['status']=='queued':
                        with transaction(self.db_path) as db:
                            self._finish(rid,'stopped',reason='旧分镜任务缺少范围，按当前候选继续',db=db)
                    self._continuous_cursor(cid,queue=[other for other in cursor['queue'] if other!=rid],
                                            runId=None,waitingRun=None,blocks=[],resumePlanBase=run['base_version_id'])
                    raise UserChange()
                if manifest.get('planSegmentFields') or manifest.get('planShotFields') or manifest.get('planSegmentDurations'):
                    from .planwriting import duration_order_errors, shooting_segments
                    from .planwriting import estimated_retime
                    with connect(self.db_path) as db:
                        decision = db.execute("SELECT reason FROM ai_decision WHERE id=? AND ref=?",
                                              (manifest.get('repairDecision'),run['base_version_id'])).fetchone()
                    if estimated_retime(decision[0] if decision else run['task_goal'],
                                        manifest.get('planShotFields'),manifest.get('planSegmentFields')):
                        with transaction(self.db_path) as db:
                            if run['status'] == 'queued':
                                self._finish(rid,'stopped',reason='文字估时或非整秒要求，保留原镜长',db=db)
                        self._continuous_cursor(cid,queue=[i for i in cursor['queue'] if i != rid],
                                                runId=None,waitingRun=None,nextRepair=None)
                        raise UserChange()
                    base_doc = self._continuous_version(run['base_version_id'])
                    with connect(self.db_path) as db:
                        script_doc = self._adopted_content(db, value['episode_id'], 'script')
                    specs = shooting_segments(script_doc) if script_doc else []
                    unexecutable = duration_order_errors(
                        base_doc, manifest.get('planSegmentFields'), manifest.get('planShotFields'),
                        specs=specs, segment_durations=manifest.get('planSegmentDurations'),
                    )
                    if not unexecutable and run['status'] == 'failed' and any(
                        tok in (run.get('diagnostic') or '') for tok in ('未产生实际改动', '无需补段总时长')
                    ):
                        unexecutable = [run['diagnostic']]
                    if unexecutable:
                        if run['status'] == 'queued':
                            with transaction(self.db_path) as db:
                                self._finish(rid, 'stopped', reason='旧时长返修要求不可执行，交回本场专家重新裁决', db=db)
                        self._continuous_cursor(
                            cid,
                            queue=[other for other in cursor['queue'] if other != rid],
                            runId=None, waitingRun=None, blocks=[], nextRepair=None,
                            resumePlanBase=run['base_version_id'],
                        )
                        raise UserChange()
            if (value.get('mode')!='fix' and run['task_stage'] in PROGRESS
                    and PROGRESS.index(run['task_stage']) < production_position(cursor)
                    and run['status'] in ('queued','failed','stopped')):
                manifest,_=self.store.load_manifest(run['manifest_relpath'])
                review_item=manifest.get('repairStep') or {}
                current_script=(production_position(cursor)==PROGRESS.index('stress')
                                and run['task_stage']=='script' and review_item.get('action')=='revise'
                                and bool(manifest.get('repairSceneIds')))
                # Binding judgments may read the locked board while assembling inputs.
                local_binding=(manifest.get('contextProfile')=='bounded_judgment' and run['task_stage']=='plan'
                               and production_position(cursor)==PROGRESS.index('prompts') and
                               manifest.get('judgmentKind') in ('提示词必用图绑定核对','当前段引用验收'))
                image_in_board=(run['purpose']=='image_assess' and production_position(cursor)==PROGRESS.index('plan'))
                image_decision=(production_position(cursor)==PROGRESS.index('plan') and run['task_stage']=='asset_design'
                                and manifest.get('contextProfile')=='bounded_judgment' and manifest.get('judgmentKind') in ('选图决定','旧修图操作补齐','素材商品关联'))
                if not current_script and not local_binding and not image_in_board and not image_decision:
                    if run['status']=='queued':
                        with transaction(self.db_path) as db:
                            self._finish(rid,'stopped',reason='沿用已完成步骤，本轮不再派发',db=db)
                    self._continuous_cursor(cid,queue=[item for item in cursor['queue'] if item!=rid],runId=None)
                    if requested_run == rid and manifest.get('contextProfile') == 'bounded_judgment':
                        raise Rejected('该判断属于已完成步骤，不能用于当前请求', system=True)
                    continue
            if (run['status']=='queued' and run['purpose']=='revise' and run['base_version_id']
                    and run['task_stage'] in ('asset_design','plan')
                    and (manifest.get('localEdit') or {}).get('field')==localrevision.NOTES
                    and not any(manifest.get(k) for k in ('planSegments','manuscriptScope','contextProfile','stageDialogue'))):
                self._resume_queued_registration(cid,run,manifest)
            if run['purpose'] in ('cold_read','comparison') or (run['purpose']=='review' and run['task_stage']=='prompts'):
                if run['status'] in ('running','preparing'):
                    self._continuous_cursor(cid,waitingRun=rid)
                    raise RunWait()
                if run['status']=='queued':
                    with transaction(self.db_path) as db:
                        self._finish(rid,'stopped',reason='旧09总体独审已退出流程，由提示词本步检查接续',db=db)
                self._continuous_cursor(cid,queue=[item for item in cursor['queue'] if item!=rid],runId=None)
                continue
            if (
                run['task_stage'] == 'plan'
                and run['purpose'] in ('create', 'revise')
                and run['status'] in ('queued', 'failed', 'stopped')
                and '具体问题：请在素材页确认必用图的目标段' in (run.get('task_goal') or '')
            ):
                if run['status'] == 'queued':
                    with transaction(self.db_path) as db:
                        self._finish(rid, 'stopped', reason='旧版必用图绑定过期误派的分镜改稿任务已取消，沿用当前分镜重新核对绑定', db=db)
                self._continuous_cursor(cid, queue=[item for item in cursor['queue'] if item != rid], runId=None, nextRepair=None)
                continue
            if run.get('reason') == '局部修订依据已变化':
                current = self._continuous_art(value['episode_id'],run['task_stage'])
                live = current['versions'][-1]['id'] if current['versions'] else current['adopted_version_id']
                self._continuous_cursor(cid,queue=[],nextRepair=None)
                # Re-evaluate the original request on today's exact scope. Do not
                # replay the old response or silently drop the desired change.
                manifest,_ = self.store.load_manifest(run['manifest_relpath'])
                edit = manifest.get('localEdit') or {}
                if edit.get('field') == localrevision.NOTES or (run['task_stage']=='plan' and edit.get('field')=='shots'):
                    self._continuous_problem(cid,'返修依据已变化，请按当前稿重新核对：'+run['task_goal'],
                                             stage=run['task_stage'],repair_base=live,note_key=edit['id'])
                self._continuous_problem(cid,run['task_goal'],stage=run['task_stage'],repair_base=live,
                                         expert_revision=True,local_edit=manifest.get('localEdit'))
            if run.get('reason') in ('取回原请求','取回冷读','取回分段'):
                local_rechecks.add(rid)
            unknown = run.get('reason') == 'submission_unknown'
            if not unknown and run['task_stage'] == 'prompts' and run['status'] == 'stopped' and run['reason'] == '用户停止':
                with connect(self.db_path) as db:
                    unknown = bool(self._unknown_resubmission(db, run))
            if (unknown or savedreply.local_only(run.get('reason')) or run.get('reason')=='服务重启时中断') and rid not in local_rechecks and run['status'] == 'failed':
                from .intake import queue_received
                with transaction(self.db_path) as db:
                    if queue_received(self, db, row(db,'SELECT * FROM run WHERE id=?',rid)):
                        local_rechecks.add(rid)
                        continue
            if unknown:
                if cursor.get('judgmentKind') == '采用素材逐段选图':
                    from .worksheetrefs import redundant_interrupted_selection
                    if redundant_interrupted_selection(self,cid,value['episode_id'],cursor,run):
                        self._continuous_log(cid,'plan','decide_skip',rid,'保留原请求的未知回执，沿用已完成的选图及专家同用途换图决定',
                                             dict(originalState='submission_unknown'))
                        self._continuous_cursor(cid,queue=[item for item in cursor['queue'] if item!=rid],runId=None)
                        continue
                reason = run['diagnostic'] or '本段已停止，原请求尚无完整回包。可从未完成的段继续。'
                self._continuous_update(cid, state='failed', reason=reason)
                raise Halt()
            if run['status'] == 'failed' and (run.get('reason') or '').split(' → 已重试为 ')[0] in FORMAT_REASONS:
                conflict = localrevision.noteprotocol.failed_registration(self, run)
                if conflict:
                    explanation = '制作提醒登记冲突，交专家重新派工：'+'；'.join(conflict['problems'])
                    prior = cursor.setdefault('noteConflictHistory', {})
                    prior[rid] = conflict
                    cursor.update(queue=[], blocks=[], autoScope=None, noteConflictHistory=prior)
                    self._continuous_update(cid, cursor=cursor, reason=explanation)
                    self._continuous_problem(cid, explanation+'。前次实际登记：'+dumps(conflict['reply']),
                                             stage=run['task_stage'], repair_base=conflict['version'], note_key=conflict['id'])
            if (run['task_stage'] == 'plan' and run['purpose'] == 'revise' and run['base_version_id']
                    and run['status'] == 'failed'
                    and any(tok in ((run.get('diagnostic') or '') + (run.get('reason') or ''))
                            for tok in ('未产生实际改动', '无需补段总时长'))):
                self._continuous_cursor(
                    cid,
                    queue=[item for item in cursor['queue'] if item != rid],
                    runId=None, waitingRun=None, blocks=[], nextRepair=None,
                    resumePlanBase=run['base_version_id'],
                )
                raise UserChange()
            if run['status']=='failed' and savedreply.local_only(run.get('reason')):
                # Re-open only the retained response. Never pass a storage fault to
                # the ordinary model retry, provider-switch or creative repair paths.
                if rid not in local_rechecks:
                    local_rechecks.add(rid)
                    with transaction(self.db_path) as db:
                        recovered = savedreply.queue(self,db,rid,segmented=True)
                    if recovered:
                        continue
                    if (run['purpose'] in ('create','revise','parallel') and run['base_version_id']
                            and not (run['reason'] or '').startswith(savedreply.MARK)):
                        try:
                            manifest,digest=self.store.load_manifest(run['manifest_relpath'])
                        except (OSError,ValueError,KeyError,TypeError,Rejected,Conflict):
                            manifest,digest={},None
                        if (digest and digest==run['input_hash'] and effectiveversions.writes_manuscript(manifest)
                                and self._release_effective_manuscript(cid,self._continuous_art(value['episode_id'],run['task_stage']),failed=rid)):
                            raise UserChange()
                block=self._recovery_block('local-receipt:'+rid,'transient')
                cursor.update(blocks=[block],autoScope=None)
                self._continuous_update(cid,state='waiting_external',cursor=cursor,
                    reason='系统正在原任务内自动恢复收稿，保留已有回包，不重新派单')
                raise Halt()
            restart=self._restart_retry(cid,run)
            if restart:
                cursor=self._continuous_record(cid)['cursor']
                cursor['queue'][0]=restart
                self._continuous_update(cid,cursor=cursor)
                continue
            if run['status'] in ('waiting_quota','failed','stopped'):
                from .segmentwriting import PROMPT_INPUT_ERROR, PROMPT_REPEAT_ERROR

                failure = (run.get('reason') or '').split(' → 已重试为 ')[0]
                if run['task_stage'] == 'asset_design' and failure == assetintake.BLOCKED:
                    if self._release_effective_manuscript(
                            cid, self._continuous_art(value['episode_id'], 'asset_design'), failed=rid):
                        raise UserChange()
                    self._continuous_update(cid, state='failed', cursor=cursor,
                                            reason=failure+'：'+(run.get('diagnostic') or ''))
                    raise Halt()
                if run['task_stage'] == 'prompts' and failure == PROMPT_INPUT_ERROR:
                    if cursor.pop('recheckPromptRun', None) == rid:
                        retry = self.retry_run(rid, **self._continuous_retry_slot(cid, run),
                                               command_id=f'{cid}:prompt-input-recheck:{rid}')
                        cursor['queue'][0] = retry['runId']
                        self._continuous_update(cid, cursor=cursor)
                        continue
                    self._continuous_update(cid, state='failed',
                        reason='09 输入校验未通过，已保存的分段仍可接续：'+run['diagnostic'])
                    raise Halt()
                if run['task_stage'] == 'plan' and run.get('reason') == '整稿校验失败':
                    # Reuse validated batches once on explicit resume. A deterministic
                    # rejection of the same saved draft is never a network outage.
                    stage, role = self._continuous_run_role(run)
                    scope = f'run:{stage}:{role}'
                    cursor['blocks'] = [b for b in cursor.get('blocks', [])
                                        if not (b.get('scope') == scope and b.get('kind') == 'transient')]
                    if cursor.pop('reassemblePlanRun', None) == rid:
                        retry = self.retry_run(rid, **self._continuous_retry_slot(cid, run),
                                               command_id=f'{cid}:reassemble-plan:{rid}')
                        cursor['queue'][0] = retry['runId']
                        self._continuous_update(cid, cursor=cursor)
                        continue
                    self._continuous_update(cid, state='failed', cursor=cursor,
                                            reason='08 分镜已保存，汇总校验未通过：' + (run.get('diagnostic') or run['reason']))
                    raise Halt()
                writer = run['purpose'] in ('create', 'revise', 'parallel')
                exhausted = failure in ('分段提示词校验失败', '分段分镜校验失败', '分段独审校验失败')
                if exhausted or failure in FORMAT_REASONS:
                    failed_header, _ = self.store.load_manifest(run['manifest_relpath'])
                    writer = writer and effectiveversions.writes_manuscript(failed_header)
                if failure in FORMAT_REASONS:
                    with connect(self.db_path) as db:
                        exhausted = bool(db.execute(
                            """SELECT 1 FROM run WHERE task_id=? AND purpose=? AND
                               (format_attempts>0 OR reason LIKE '回包两次不符合契约%' OR EXISTS (
                                   SELECT 1 FROM command c WHERE c.kind='retry_run'
                                   AND (instr(c.command_id,':format-switch:')>0 OR instr(c.command_id,':manual-prompt-repair:')>0)
                                   AND json_extract(c.result,'$.runId')=run.id)) LIMIT 1""",
                            (run['task_id'], run['purpose'])).fetchone())
                    exhausted = exhausted or bool(failed_header.get('singleCorrection'))
                if exhausted:
                    if writer and self._release_effective_manuscript(
                            cid, self._continuous_art(value['episode_id'], run['task_stage']), failed=rid):
                        raise UserChange()
                    # Authorization is for this exact failed run, independent of the selected model.
                    manual = cursor.pop('recheckPromptRun', None) == rid and cursor.get('explicitResumeRun') == rid
                    if manual:
                        slot = self._continuous_retry_slot(cid, run)
                        prompt_resume = writer and run['task_stage'] == 'prompts' and failure == '分段提示词校验失败'
                        retry = self.retry_run(rid, **slot, command_id=f'{cid}:manual-prompt-repair:{rid}')
                        cursor.pop('explicitResumeRun', None)
                        cursor['queue'][0] = retry['runId']
                        if prompt_resume and retry['runId'] != rid:
                            cursor['promptResumeRun'] = retry['runId']
                        self._continuous_update(cid, cursor=cursor)
                        continue
                    message = (corrections.EXHAUSTED if run['format_attempts'] >= 2 else
                               PROMPT_REPEAT_ERROR if run['task_stage'] == 'prompts' else '原任务已补正一次，仍未通过')
                    self._continuous_update(cid, state='failed', cursor=cursor,
                                            reason=message+'：'+(run.get('diagnostic') or failure))
                    raise Halt()
                if run['purpose'] in ('create','revise','parallel') and (run.get('reason') or '').split(' → 已重试为 ')[0] in FORMAT_REASONS:
                    retry=self._format_retry(cid,run,cursor)
                    cursor['queue'][0]=retry
                    self._continuous_update(cid,cursor=cursor)
                    continue
                if run['status']!='waiting_quota' and cursor.get('retried',{}).get(rid):
                    blocks = self._run_blocks(run)
                    if (run['purpose']=='review' or run['reason'] not in FORMAT_REASONS) and not blocks:
                        stage, role = self._continuous_run_role(run)
                        blocks = [self._recovery_block(f'run:{stage}:{role}', 'transient', provider=run['provider'],
                                                       role=role, model=run['requested_model'], effort=run['requested_effort'])]
                    self._continuous_problem(cid,run.get('diagnostic') or run.get('reason') or '运行失败',blocks=blocks)
                retry=self.retry_run(rid,command_id=f'{cid}:retry:{rid}',**self._continuous_retry_slot(cid,run))['runId']
                cursor['queue'][0]=retry
                cursor.setdefault('retried',{})[retry]=True
                self._continuous_update(cid,cursor=cursor)
                continue
            follow=self.execute_run(rid) if run['status']=='queued' else []
            with connect(self.db_path) as db:
                run=dict(row(db,'SELECT * FROM run WHERE id=?',rid))
            if run['status']=='waiting_quota':
                self._continuous_problem(cid,'执行器额度用完，等待自动恢复',blocks=self._run_blocks(run))
            if run['status']=='failed':
                continue
            if run['status']!='succeeded':
                if run['status'] in ('running','preparing'):
                    self._continuous_cursor(cid,waitingRun=rid)
                    self._continuous_update(cid,reason=None)
                    raise RunWait()
                self._continuous_problem(cid,run.get('reason') or '运行尚未完成')
            cursor=self._continuous_record(cid)['cursor']
            cursor.pop('waitingRun',None)
            local_scope='local-receipt:'+rid
            if any(b['scope']==local_scope for b in cursor.get('blocks',[])):
                cursor['blocks']=[b for b in cursor['blocks'] if b['scope']!=local_scope]
                cursor['autoScope']=None
            cursor['queue']=[*cursor['queue'][1:],*follow]
            self._continuous_update(cid,cursor=cursor)
            self._continuous_checkpoint(cid)
            if only_requested:
                return rid

    def _continuous_art(self,eid,stage):
        art=next((a for a in self.episode_view(eid)['artifacts'] if a['stage']==stage),None)
        working=workflow.binding_candidate.get()
        if stage=='plan' and working and working['episode']==eid and art:
            return dict(art,adopted_version_id=working['version'])
        return art

    def _continuous_note_errors(self,eid,stage,content):
        """Diagnostic for historical registers, never a condition on a creative task."""
        from . import productionnotes
        if stage not in ('asset_design','plan'):return []
        with connect(self.db_path) as db:basis=productionnotes.context(db,eid)
        return productionnotes.check(stage,content,basis,coverage=False)

    @staticmethod
    def _manuscript_structure_errors(stage,content):
        if stage!='plan':return []
        return [str(shot.get('id','镜头'))+' 缺少 visibleRoles 或 propStates'
                for shot in content.get('shots',[]) if not isinstance(shot.get('visibleRoles'),list)
                or not isinstance(shot.get('propStates'),dict)]

    def _continuous_submit_review(self, cid, version_id, command_id):
        with connect(self.db_path) as db:
            if self._latest_review(db,version_id):
                return
        try:
            job = self.submit_review(version_id, command_id)
        except Rejected as exc:
            self._continuous_problem(cid, '原稿已保留，独审尚未派发：'+str(exc),
                                     blocks=[self._recovery_block('review:'+version_id, 'transient', role='review')])
        self._continuous_execute(cid, job['runId'])

    def _continuous_reference_after_writing(self,cid,vid,order_id,*,text_revised=True):
        from . import referenceops
        eid=self._continuous_record(cid)['episode_id'];plan=self._continuous_version(vid)
        with connect(self.db_path) as db:
            order=db.execute('SELECT * FROM ai_decision WHERE id=?',(order_id,)).fetchone();detail=json.loads(order['detail'])
            shot_ids={s for op in detail['referenceOps'] for s in op['shots']}
        previous=self._continuous_version(order['ref'])
        by_shot={s['id']:s['segment'] for board in (previous,plan) for s in board['shots']}
        groups={}
        for shot in sorted(shot_ids):
            groups.setdefault(by_shot.get(shot),set()).add(shot)
        ops=[]
        reasons=[]
        for sid,targets in groups.items():
            shots=[s for s in plan['shots'] if s['id'] in targets]
            with connect(self.db_path) as db:
                material,candidates=referenceops.material(self,db,eid,plan,[s['id'] for s in shots])
            material.update(originalReferenceOps=[dict(op,shots=[i for i in op['shots'] if i in targets])
                                                  for op in detail['referenceOps'] if targets.intersection(op['shots'])],
                            originalInstruction=order['reason'],shots=shots)
            answer,_=self._continuous_bounded_json(cid,'正文后引用对齐',vid+':'+order_id+':'+str(sid),
                '只将本段原引用修订对齐到当前镜头和导演要求，不扩大改稿范围。原操作与导演要求冲突时可以 action=adopt、referenceOps=[] 撤回原引用操作并说明理由。'+referenceops.INSTRUCTION,
                material,lambda a: referenceops.validate(a,material) or ([] if not a.get('manuscriptChange') and (a.get('referenceOps') or a.get('action')=='adopt' and a.get('reason')) else ['本次只落实引用操作']),stage='plan')
            ops.extend(referenceops.resolve(answer,candidates,plan))
            if answer.get('reason'):
                reasons.append(answer['reason'])
        detail.update(referenceOps=ops,referenceBasis={s['id']:referenceops.shot_basis(s) for s in plan['shots']},manuscriptChange=False,textRevised=text_revised,
                      textBaseVersion=order['ref'] if text_revised else None,
                      referencePlanBase=self._continuous_record(cid)['cursor']['base'].get('plan'),supersedesOrder=order_id)
        new_order=referenceops.record_order(self,cid,vid,'；'.join(reasons) or order['reason'],detail)
        referenceops.apply(self,cid,vid,new_order)

    def _inspect_manuscript(self,cid,vid):
        from . import expertrules
        with transaction(self.db_path) as db:
            item = expertrules.manuscript(db,vid,cid)
        self._expert_rule_inspect(cid,item)

    def _stage_ruling(self,cid,stage,version,gate,revision=None):
        from . import productionnotes, spcreative
        vid=version['id']
        self._inspect_manuscript(cid,vid)
        review=gate.get('review')
        with connect(self.db_path) as db:
            eid=self._continuous_record(cid)['episode_id']
            if stage=='asset_design':
                version=dict(version,content=productionnotes.effective_design(db,eid,vid,version['content']))
            upstream={'characters':'story','world':'story','treatment':'story','script':'treatment','stress':'script','asset_design':'script','plan':'script','prompts':'plan'}.get(stage)
            source=self._adopted_content(db,eid,upstream) if upstream else None
            creative_script = None
            if stage in ('script', 'stress') and spcreative.project(db, eid):
                if stage == 'stress':
                    creative_script = adopted(db, eid).get('script')
                elif spcreative.skipped(db, eid):
                    creative_script = vid
            settings=self._kickoff(db,eid).get('settings_snapshot')
            if review:
                opinion=db.execute('SELECT observations,reviewer FROM review WHERE id=?',(review['id'],)).fetchone()
                review=dict(review,observations=json.loads(opinion['observations']),reviewer=opinion['reviewer'])
            issues=[dict(r) for r in db.execute('SELECT loc,category,setting_id,setting_content,reason,blocking FROM issue WHERE review_id=? ORDER BY ordinal', (review['id'],))] if review else []
            if revision:
                material, acceptance = revision
            elif stage=='plan' and isinstance(version['content'],dict):
                # First rulings cover every adopted scene, independent of the
                # number and location of issues. Slice only at the scene boundary.
                script=source or {}
                material=dict(version=vid,stage=stage,settings=settings,review=review,issues=issues,
                              scriptScenes=script.get('scenes',[]),scriptSegments=script.get('shootingSegments',[]))
                if review:
                    # A review may cite an episode-level setting or the version
                    # itself. Use the original scene receipt to locate that evidence.
                    parts=db.execute("""SELECT s.fields FROM review v JOIN run r ON r.id=v.run_id
                        JOIN prompt_segment_progress p ON p.run_id=r.id
                        JOIN prompt_segment_result s ON s.task_id=r.task_id AND s.basis=p.basis
                        WHERE v.id=? AND s.segment LIKE 'scene:%'""",(review['id'],))
                    material['sceneReviews']={p['sceneId']:p for p in (json.loads(r[0]) for r in parts)}
            else:
                material=dict(version=vid,stage=stage,content=version['content'],upstream=source,settings=settings,review=review,issues=issues)
            if not revision and version.get('source_run_id') and version.get('base_id'):
                run=db.execute('SELECT manifest_relpath FROM run WHERE id=?',(version['source_run_id'],)).fetchone()
                if run:
                    snapshot,_=self.store.load_manifest(run[0])
                    scope=snapshot.get('manuscriptScope')
                    located=self.store.run_dir(version['source_run_id'])/'scope'/'result.json'
                    if not scope and located.is_file():scope=json.loads(located.read_bytes()).get('scope')
                    if scope:
                        from . import manuscriptscope
                        base=self._continuous_version(version['base_id'])
                        material=dict(version=vid,stage=stage,scope=scope,issues=issues,review=review,
                                      before=manuscriptscope.selected(stage,base,scope),
                                      after={k:(version['content'][k][len(base.get(k,[])):] if ids=={'add':'scene'} else
                                                manuscriptscope.selected(stage,version['content'],{k:ids})[k]) for k,ids in scope.items()})
                        if stage in manuscriptparts.EARLY:
                            material['targetStatus'] = manuscriptscope.progress(stage, base, version['content'], scope)
            if stage=='stress':
                from .topicruntime import read_runtime
                kickoff = self._kickoff(db,eid)
                material['episodeSpec'] = kickoff['spec']
                material['topicRuntime'] = read_runtime(db,kickoff['topic_id']) if kickoff['topic_id'] else None
                report_issues=version['content'].get('issues',[])
                sources={issue_stage(i.get('stage')) for i in report_issues}
                if 'script' in sources or 'stress' in sources:
                    sources.add('treatment')
                material['issueSources']={s:self._adopted_content(db,eid,s) for s in sorted(sources & {'story','characters','world','treatment'})}
            if stage in ('story','characters','world','treatment','script','stress'):
                applicable = decisions.decision_entries(db,eid,stage)
                if applicable:
                    material['directorDecisions']=json.loads(applicable[0]['text'])
            reference_material=None;reference_candidates={}
            if stage=='plan':
                from . import referenceops
                plan_doc=version['content']
                if revision:
                    selected={s['id'] for s in plan_doc['shots'] if s['segment'] in acceptance['checked']}
                else:selected={s['id'] for s in plan_doc['shots']}
                reference_material,reference_candidates=referenceops.material(self,db,eid,plan_doc,selected,only_bound=bool(revision and localrevision.local_manifest(self,db,vid).get('localEdit')))
                material['referenceCorrection']=reference_material
                material['imageIds']=list(dict.fromkeys(material.get('imageIds',[])+reference_material['imageIds']))
            if stage=='prompts':
                # Legacy 09 reviews may contain outstanding findings. Only present their locations.
                locations={json.loads(i['loc']).get('objectId') for i in issues}
                segments=version['content']['segments']
                plan=self._adopted_plan(db,eid) or {}
                locations.update(sh['segment'] for sh in plan.get('shots',[]) if sh['id'] in locations)
                material=dict(version=vid,stage=stage,issues=issues,
                              segments={sid:entry for sid,entry in segments.items() if sid in locations})
            if stage=='publish':
                from . import publishreview
                material=publishreview.material(self,db,cid,eid,version,settings)
        history=self._continuous_record(cid)['cursor'].get('repairHistory',{}).get(stage+':采用决定',[])
        if not revision and stage!='publish':material['revisionHistory']=dict(completedRounds=len(history),recentReasons=[a['reason'] for a in history[-3:]])
        ids=(set(s['id'] for s in version['content']['segments']) if stage=='plan'
             else set(version['content']['segments']) if stage=='prompts' else set())
        def normalize_reminder_item(item):
            if not isinstance(item, dict) or 'field' in item or not isinstance(item.get('id'), str):
                return item
            if 'expectedResponse' in item:
                response = item['expectedResponse']
                if isinstance(response, dict) and all(response.get(k) for k in ('owner', 'status', 'reason')) and isinstance(response.get('whereIds'), list):
                    return dict(item, field=localrevision.NOTES)
                return item
            if any(k in item for k in ('status', 'owner', 'reason')):
                return dict(field=localrevision.NOTES, id=item['id'],
                            whereIds=item.get('whereIds', []), expectedResponse=item)
            return item

        def normalize_reminder_edits(answer):
            if stage not in ('asset_design', 'plan') or answer.get('action') != 'revise':
                return answer
            result = dict(answer)
            for key in ('localEdit', 'reminderEdits'):
                if isinstance(result.get(key), list):
                    result[key] = [normalize_reminder_item(item) for item in result[key]]
            if 'reminderEdit' in result:
                result['reminderEdit'] = normalize_reminder_item(result['reminderEdit'])
            reminders = result.get('reminderEdits') or []
            if (stage == 'asset_design' and reminders and not result.get('localEdit')
                    and not result.get('manuscriptScope') and isinstance(result.get('assetIds'), list)
                    and all(isinstance(e, dict) and isinstance(e.get('whereIds'), list)
                            and all(isinstance(k, str) for k in e['whereIds']) for e in reminders)
                    and all(isinstance(k, str) for k in result['assetIds'])
                    and set(result['assetIds']) <= {k for e in reminders for k in e['whereIds']}
                    and re.search(r'(?:仅修改提醒登记|不涉及正文)', result.get('reason', ''))
                    and '除' not in result['reason']):
                result.pop('assetIds')
            return result

        def validate(answer):
            if not isinstance(answer,dict) or answer.get('action') not in actions or not isinstance(answer.get('reason'),str) or not answer['reason'].strip():
                return ['缺少有效采用决定或理由']
            if prompt_checks and (conflicts := imageproof.ruling_conflicts(self, prompt_checks, answer)):
                return conflicts
            if prompt_checks and 'approvedPromptKeys' in answer:
                approved = answer['approvedPromptKeys']
                if (not isinstance(approved, list) or any(not isinstance(k,str) or k not in prompt_checks for k in approved)
                        or (answer['action']=='adopt' and set(approved)!=set(prompt_checks))):
                    return ['请逐卡核对，只有全部通过才能采用，approvedPromptKeys 只列实审通过的卡']
            if stage=='asset_design' and answer['action']=='adopt':
                errors = assetnoteexpert.ruling_errors(answer, version['content'], note_basis)
                if errors:
                    return errors
            answer = normalize_reminder_edits(answer)
            raw_local = answer.get('localEdit')
            batch_reminders = []
            list_asset_edits = []
            single_local = raw_local
            if isinstance(raw_local, list):
                if answer['action'] != 'revise' or stage not in ('asset_design', 'plan') or not raw_local:
                    return ['仅在 07 或 08 退回改稿时填写多条局部修改']
                for x in raw_local:
                    if stage == 'asset_design' and isinstance(x, dict) and x.get('field') == 'assets':
                        list_asset_edits.append(x)
                    else:
                        batch_reminders.append(x)
                single_local = None
            if answer.get('reminderEdits') is not None:
                if answer['action'] != 'revise' or stage not in ('asset_design', 'plan'):
                    return ['仅在 07 或 08 退回改稿时填写 reminderEdits']
                if not isinstance(answer['reminderEdits'], list) or not answer['reminderEdits']:
                    return ['reminderEdits 须为非空制作提醒修改数组']
                batch_reminders.extend(answer['reminderEdits'])
            for a_edit in list_asset_edits:
                if isinstance(a_edit, dict) and 'expectedResponse' in a_edit:
                    return ['expectedResponse 仅用于制作提醒登记（productionNoteResponses）；修改素材卡正文请仅填 {"field":"assets","id":"卡号"}，并在 reason 中写明改法']
                try:
                    localrevision.validate_scope(stage, a_edit, version['content'], local_notes)
                except Rejected as exc:
                    return [str(exc)]
            list_asset_ids = list(dict.fromkeys(a['id'] for a in list_asset_edits))
            ref_only_plan = bool(stage == 'plan' and answer.get('referenceOps') and answer.get('manuscriptChange') is False)
            if single_local is not None:
                allow_ref_note = ref_only_plan and isinstance(single_local, dict) and single_local.get('field') == localrevision.NOTES
                if answer['action'] != 'revise' or (answer.get('referenceOps') and not allow_ref_note):
                    return ['仅在单项改稿时填写 localEdit']
                if isinstance(single_local, dict) and single_local.get('field') != localrevision.NOTES and 'expectedResponse' in single_local:
                    return ['expectedResponse 仅用于制作提醒登记（productionNoteResponses）；修改素材卡正文请仅填 {"field":"assets","id":"卡号"}，并在 reason 中写明改法']
                try:
                    localrevision.validate_scope(stage, single_local, version['content'], local_notes)
                    edit = single_local
                    if edit.get('field') == localrevision.NOTES and not answer.get('segments') and not answer.get('assetIds'):
                        with connect(self.db_path) as db:
                            errors = localrevision.noteprotocol.response_errors(stage, edit['id'], edit.get('expectedResponse'), version['content'], localrevision.pn.context(db,eid))
                        if errors:return errors
                except Rejected as exc:
                    return [str(exc)]
            if answer.get('reminderEdit') is not None:
                if answer['action'] != 'revise' or stage not in ('asset_design', 'plan'):
                    return ['仅在 07 或 08 退回改稿时填写 reminderEdit']
                if not isinstance(answer['reminderEdit'], dict) or answer['reminderEdit'].get('field') != localrevision.NOTES:
                    return ['reminderEdit 仅用于指定制作提醒修改范围']
                try:
                    localrevision.validate_scope(stage, answer['reminderEdit'], version['content'], local_notes)
                except Rejected as exc:
                    return [str(exc)]
            if batch_reminders:
                no_body_edits = (
                    not answer.get('segments') and not answer.get('assetIds') and not list_asset_ids
                    and not (isinstance(single_local, dict) and single_local.get('field') != localrevision.NOTES)
                )
                for item in batch_reminders:
                    if not isinstance(item, dict) or item.get('field') != localrevision.NOTES:
                        return ['批量制作提醒修改中每项须指定 productionNoteResponses']
                    try:
                        localrevision.validate_scope(stage, item, version['content'], local_notes)
                    except Rejected as exc:
                        return [str(exc)]
                    if no_body_edits:
                        with connect(self.db_path) as db:
                            errors = localrevision.noteprotocol.response_errors(stage, item['id'], item.get('expectedResponse'), version['content'], localrevision.pn.context(db, eid))
                        if errors:
                            return errors
            if answer.get('assetIds') is not None:
                if stage != 'asset_design' or answer['action'] != 'revise':
                    return ['仅在 07 退回改稿时填写 assetIds']
                known_assets = set(localrevision.index(version['content'].get('assets', [])))
                if (not isinstance(answer['assetIds'], list) or not answer['assetIds']
                        or any(not isinstance(a, str) or a not in known_assets for a in answer['assetIds'])):
                    return ['assetIds 须为本版已有素材卡编号数组']
                if isinstance(single_local, dict) and single_local.get('field') == 'assets' and list(answer['assetIds']) != [single_local.get('id')]:
                    return ['assetIds 与 localEdit 指向了不同的素材卡，请明确本次要修改的素材卡编号']
                if list_asset_ids and list(answer['assetIds']) != list_asset_ids:
                    return ['assetIds 与 localEdit 指向了不同的素材卡，请明确本次要修改的素材卡编号']
            if stage == 'asset_design' and answer['action'] == 'revise':
                has_reminder_edit = bool(
                    batch_reminders
                    or answer.get('reminderEdit')
                    or (isinstance(single_local, dict) and single_local.get('field') == localrevision.NOTES)
                )
                if has_reminder_edit and (answer.get('assetIds') or list_asset_ids):
                    reason = answer['reason']
                    prohibitions = re.finditer(r'(?:仅|只)(?:修改|修正|改|更新)提醒|不(?:涉及|改|动)(?:素材卡)?正文', reason)
                    # A restriction on the remainder leaves the explicitly named card in scope.
                    if any(not re.search(r'除[^。；;，,！？!?\n]*外[，,\s]*$', reason[:match.start()])
                           or not (list_asset_ids or (single_local or {}).get('field') == 'assets')
                           for match in prohibitions):
                        return ['仅修改制作提醒登记、不改素材卡正文时，请不要填写 assetIds 或 assets 局部修改；提醒涉及的卡号填在各条提醒的 whereIds 中即可']
            if (stage == 'asset_design' and answer['action'] == 'revise'
                    and not answer.get('assetIds') and not list_asset_ids and not single_local and not answer.get('reminderEdit')
                    and not batch_reminders and not answer.get('manuscriptScope')):
                return ['07 素材退回改稿时须在 assetIds 点名素材卡编号，或在 localEdit/reminderEdits 指定修改范围']
            if stage in ('story', 'characters', 'world', 'treatment', 'script') and answer['action'] == 'revise' and not single_local:
                from . import manuscriptscope as _ms
                fields_catalog = _ms.catalog(stage, version['content'])
                scope_errors = _ms.validate(answer.get('manuscriptScope'), fields_catalog)
                if scope_errors:
                    return scope_errors
                try:
                    manuscriptparts.refine(stage, version['content'], answer['manuscriptScope'],
                                           answer['reason'], answer.get('anchors'))
                except ValueError as exc:
                    return [str(exc)]
            if answer.get('manuscriptScope') is not None and stage in ('asset_design',):
                from . import manuscriptscope as _ms
                fields_catalog = _ms.catalog(stage, version['content'])
                scope_errors = _ms.validate(answer.get('manuscriptScope'), fields_catalog)
                if scope_errors:
                    return scope_errors
            if stage=='stress':
                with connect(self.db_path) as db:
                    script_doc = self._adopted_content(db, eid, 'script') or {}
                return stressrouting.ruling_errors(answer, version['content'], script_scenes=script_doc.get('scenes'))
            if answer['action']=='consult':
                scope=answer.get('segments')
                if not isinstance(scope,list) or not scope or not all(isinstance(s,str) and s in consult_order for s in scope):
                    return ['请点名本次验收范围内的复看段号']
            no_segment_needed = bool(
                (single_local and not answer.get('segments'))
                or ((batch_reminders or answer.get('reminderEdit')) and not answer.get('segments') and (not answer.get('referenceOps') or ref_only_plan))
                or ref_only_plan
            )
            if ids and answer['action']=='revise' and not no_segment_needed:
                scope=answer.get('segments')
                if not isinstance(scope,list) or not scope or not all(isinstance(s,str) and s in ids for s in scope):
                    return ['请在 segments 数组列出需要改动的实际段号']
            if stage=='plan':
                errors=referenceops.validate(answer,reference_material)
                if errors:return errors
                if (answer.get('shotFields') or answer.get('requiredShotFields') or answer.get('segmentFields')) and answer.get('manuscriptChange') is False:
                    return ['只改引用时不填写镜头正文字段']
                if answer['action']=='revise' and (answer.get('segmentFields') is not None or answer.get('shotFields') is not None or answer.get('requiredShotFields') is not None or answer.get('segmentDurations') is not None or not (
                    (single_local or {}).get('field')=='shots'
                    or (single_local or {}).get('field')==localrevision.NOTES and not answer.get('segments')
                    or (batch_reminders or answer.get('reminderEdit')) and not answer.get('segments')
                    or ref_only_plan
                )):
                    from .planwriting import ruling_scope_errors, shooting_segments
                    with connect(self.db_path) as db:
                        script_doc = self._adopted_content(db, eid, 'script')
                    specs = shooting_segments(script_doc) if script_doc else []
                    return ruling_scope_errors(version['content'], answer, specs=specs)
            if stage=='publish':
                return publishreview.validate_fixes(
                    answer, version['content'],
                    aspect_ratio=(material.get('adoptedContext') or {}).get('aspectRatio'),
                )
            return []
        instruction=(
            '你是本步最终拍板专家。请阅读本步候选、独审意见与问题列表，独立评定决定采用（adopt）或退回写稿人（revise）。'
            '独审对风险和严重性的标记只是意见。由你根据当前稿、锁定原文、导演决定和项目设定独立核实。'
            '结合已修轮次和最近修法权衡新意见；已多轮返修时做最终取舍，能用即采用，确需再改须给写稿人可执行的局部改法。'
            '确需退回改稿时，也只在 reason 中列出你独立认定的必改项，不要把独审挑刺照单全收。'
            'reply 内提交 {"action":"adopt 或 revise","reason":"独立评定理由或具体必改要求"}。'
            +('退回时在 segments 数组中逐项列出要交给写稿人的段号。' if ids else ''))
        local_notes = []
        if stage in ('asset_design','plan'):
            with connect(self.db_path) as db:
                registration_basis=localrevision.registration_basis(db,eid,stage)
                if stage == 'asset_design':
                    note_basis = productionnotes.context(db, eid)
                    local_notes = note_basis['notes']
                else:
                    handoff = productionnotes.scoped_handoff(productionnotes.model_context(db,eid),set())
                    local_notes = handoff['notes']
                    if local_notes:
                        material['productionHandoff']=handoff
                if local_notes and not revision:
                    material['productionNotes']=local_notes
                edit_manifest = localrevision.local_manifest(self,db,vid)
                if edit_manifest.get('localEdit'):
                    scope = edit_manifest['localEdit']
                    data,_ = localrevision.material(self,db,dict(episode_id=eid,project_id=self._episode_in(db,eid)['project_id'],stage=stage),scope,version['content'])
                    if stage=='asset_design':
                        artifact=db.execute('SELECT * FROM artifact WHERE episode_id=? AND stage=?',(eid,stage)).fetchone()
                        edits=localrevision.pending_edits(self,db,vid,artifact['adopted_version_id'])
                        if edits:
                            parts=[]
                            for parent,edit in edits:
                                current=data if edit==scope else localrevision.material(self,db,artifact,edit,version['content'])[0]
                                before=localrevision.index(self._continuous_version(parent).get(edit['field'],[])).get(edit['id'])
                                parts.append(dict(edit=edit,before=before,current=current))
                            material=dict(version=vid,stage=stage,**parts[0],review=review,issues=issues,
                                imageIds=sorted({v for p in parts for v in p['current']['imageIds']}))
                            catalog_codes=sorted({v for p in parts for v in p['current'].get('catalogImageCodes',[])})
                            if catalog_codes:
                                material['catalogImageCodes']=catalog_codes
                            if len(parts)>1:
                                material['otherPendingEdits']=parts[1:]
                    else:
                        material['reminderEvidence'] = data
                        material['imageIds']=list(dict.fromkeys(material.get('imageIds',[])+data['imageIds']))
                        if data.get('catalogImageCodes'):
                            material['catalogImageCodes']=data['catalogImageCodes']
            instruction += localrevision.INSTRUCTION
            if stage == 'asset_design':
                instruction += ' 只因登记不齐不得退回正文。确需修改卡片时点名实际素材卡。'
            with connect(self.db_path) as db:
                applicable=decisions.decision_entries(db,eid,stage)
                if applicable:
                    material['directorDecisions']=json.loads(applicable[0]['text'])
                recovered=self._continuous_record(cid)['cursor'].get('recoveredDrafts',{}).get(stage)
                if recovered:
                    original=row(db,'SELECT display_no,content FROM version WHERE id=?',recovered['version'])
                    edit=recovered.get('edit') or {}
                    source=dict(version=recovered['version'],number=original['display_no'])
                    if edit.get('field')==localrevision.NOTES:
                        source['reminder']=localrevision.index(json.loads(original['content']).get(localrevision.NOTES,[])).get(edit['id'])
                    material['directorDraft']=source
                    instruction+='本轮已从导演更新的底稿接续。结合当前有效导演决定，在理由中明确说明原返修点是否落实及依据。'
        if stage in workflow.MANUSCRIPT_REVIEW_STAGES:
            instruction += '当前稿须局部修改时，请在 anchors 数组附上本阶段涉及的场号、镜号或简短原文。每项必改写清不改的具体后果、最少改哪一处、改到什么效果即可采用。一镜能解决就只派那一镜所在段。'
        if stage=='plan':
            instruction += revisionreview.PLAN_THRESHOLD+referenceops.INSTRUCTION
            if local_notes:
                instruction += ' 登记或引文问题不退回写稿人，只按本场实际内容裁决。'
            from .planwriting import SHOT_EDIT_FIELDS
            instruction += (
                '只改具体镜头时，在 shotFields 逐镜列出可改字段，例如 {"实际镜号":["continuity"]}，'
                '并在 segments 列所属段。anchors 只列确实要写入的镜号，邻镜只在理由中引用。'
                '同一镜有多项必须一起落实时，在 requiredShotFields 逐镜列出这些必改字段。仅允许联动的字段不列为必改。'
                '返修验收时对照本场 shotFieldStatus 核实原问题是否已解决，允许联动但无需改变的字段保留原样。'
                '补整段总时长时，在 segmentFields 填 {"实际段号":["duration_ms"]}，由系统按已采用的段时长补齐（段总时长已与剧本一致时勿填）。'
                '调整镜头时长时，单镜 duration_ms 只能为 1000、2000 或 3000 毫秒整数，同段各镜之和须等于本轮确定的段总时长（不填 1500/3500 等非整秒）；'
                '段总时长沿用已采用预算；确须重排镜头时长时至少点名两个镜头。'
                '保留原镜时长时不将镜头列入 shotFields 或 anchors；同段还有画面问题时另列对应的镜头字段。'
                '确需整段重排才将该段列入 wholeSegments。'
                '可改镜头字段：' + '、'.join(sorted(SHOT_EDIT_FIELDS)) + '。'
            )
        from . import manuscriptscope
        if stage in manuscriptscope.STAGES and stage not in ('asset_design','publish'):
            instruction+=' 局部修改时在 manuscriptScope 点名字段，数组字段的值为实际条目编号数组，普通文本字段的值为 null。'
            material['writableLocations']=manuscriptscope.catalog(stage,version['content'])
            if stage == 'story':
                parts = manuscriptparts.paragraphs(version['content'].get('synopsis'))
                if len(parts) > 1:
                    material['synopsisParagraphs'] = {i: m[0][:40] for i, m in parts.items()}
                    instruction += '只改梗概部分段落时，synopsis 填 {"paragraphs":["实际段号"]}，参照段不要列入。'
            if stage == 'characters':
                instruction += '只改角色卡某字段时，characters 填 {"实际角色编号":["identity"]} 等具体字段，整张卡才填编号数组。'
            if material.get('targetStatus'):
                instruction += '逐项核对 targetStatus，未变项须判断是否确需修改。可说明理由沿用原文，只退回仍需改动的条目。'
        if stage=='publish':
            instruction += publishreview.INSTRUCTION
        if stage == 'asset_design':
            from . import assetnoteexpert
            material = productionnotes.asset_ruling_material(material, version['content'], note_basis)
            if material.get('productionNotes'):
                instruction += assetnoteexpert.INSTRUCTION
        if stage in productionnotes.STAGES:
            # Also changes the judgment basis, so a cached old deletion order is not reused.
            instruction += productionnotes.MODEL_BOUNDARY
            material = productionnotes.model_value(material)
        from . import imageproof
        prompt_checks = {}
        if stage == 'asset_design':
            prompt_checks = imageproof.for_ruling(self, cid, eid, version, material)
            if prompt_checks:
                material['imagePromptChecks'] = {k:imageproof.materials(p) for k,p in prompt_checks.items()}
                instruction += imageproof.RULING
        elif stage == 'script':
            instruction += imageproof.SCRIPT
        actions = {'adopt','revise'}
        kind = '采用决定'
        if stage=='stress':
            actions={'adopt','revise_report'}
            instruction=stressrouting.INSTRUCTION + imageproof.SCRIPT + ' reply 提交含 action、reason 的 JSON；仅 revise_report 另填 reportFields。'
            from .effectiveversions import manuscripts
            current = self._continuous_record(cid)
            report_art = self._continuous_art(current['episode_id'], 'stress')
            with connect(self.db_path) as db:
                material['reportLimitReached'] = (current['cursor'].get('stressReports', 0) >= stressrouting.REPORT_LIMIT
                                                  or len(manuscripts(self, db, report_art)[1]) >= effectiveversions.LIMIT)
            if material['reportLimitReached']:
                instruction+=' 已达到整份报告上限，请作最终取舍。报告本身确有硬伤时，只允许点名字段的局部勘误。'
        if revision:
            kind = '返修验收'
            if ids:
                ids.intersection_update(set(acceptance['checked']) | {e['shot']['segment'] for e in material['handoffs']})
            instruction += '本轮只验收 repairInstruction 和改动实际影响的接点。达标且未因本次改动引出硬伤即采用，不另开清单。'
            if stage=='plan':
                instruction+='对于 sourceOnly 里的段，只核对变化的剧本或参考用途与该段的关系，沿用原有动作结论。'
                handoff_segments={e['shot']['segment'] for e in material['handoffs']}
                reviewable=set(acceptance['checked']) | handoff_segments
                plan_order=[s['id'] for s in sorted(version['content']['segments'],key=lambda s:s['order'])]
                consult_order=[sid for sid in dict.fromkeys(plan_order+acceptance['checked']) if sid in reviewable]
                actions.add('consult')
                instruction += '确需独审复看时可选 consult，segments 点名本轮受影响的段或相邻接点段，reason 只写需要复看的具体问题。'
        if stage in productfacts.STAGES:
            with connect(self.db_path) as db:
                marketing = productfacts.enabled(db, eid)
        else:
            marketing = False
        if creative_script:
            instruction += spcreative.RULING
        ruling_material = material
        if stage == 'plan':
            from . import boardsegments
            answer, ruling_basis = boardsegments.run_scene_ruling(
                self, cid, eid, version, kind, instruction, material, reference_candidates, validate, actions, marketing
            )
        elif marketing:
            answer,ruling_basis=productfacts.ruling(self,cid,eid,stage,version,kind,instruction,ruling_material,validate,actions)
        else:
            answer,ruling_basis=self._continuous_bounded_json(cid,kind,vid,instruction,ruling_material,validate,stage=stage)
        if answer['action']=='consult':
            from . import planscenes
            script_hint = dict(scenes=material.get('scriptScenes') or [], shootingSegments=material.get('scriptSegments') or [])
            resolved = planscenes.resolve_plan_scenes(version['content'], script_hint)
            requested_set = set(answer['segments'])
            scene_groups = [
                (u['sceneId'], [sid for sid in u['segmentIds'] if sid in requested_set])
                for u in resolved['scenes']
            ]
            scene_groups = [(sc, sids) for sc, sids in scene_groups if sids]
            opinions=[]
            for scene_id, scope in scene_groups:
                request=revisionreview.consult_material(material,dict(answer,segments=scope,sceneId=scene_id))
                opinion,_=self._continuous_bounded_json(cid,'返修独审复看',vid+':'+scene_id+':'+','.join(scope),
                    f'按分场独立复看本场（{scene_id}）指定问题与片段，只核对本场所给镜头及同场内接点，严禁跨分场对照，写出依据。reply 只提交 {{"opinion":"具体意见"}}，交专家拍板。',
                    request,lambda a: [] if isinstance(a,dict) and isinstance(a.get('opinion'),str) and a['opinion'].strip() else ['缺少复看意见'],
                    stage=stage)
                opinions.append(dict(scene=scene_id,segments=scope,opinion=opinion['opinion']))
            actions.remove('consult')
            if stage == 'plan':
                from . import boardsegments
                answer, _ = boardsegments.run_scene_ruling(
                    self, cid, eid, version, '复看后验收',
                    instruction + '复看已完成，本次直接采用或局部退回。',
                    dict(material, localReview=opinions), reference_candidates, validate, actions, marketing,
                )
            else:
                material=dict(ruling_material,localReview=opinions)
                answer,_=self._continuous_bounded_json(cid,'复看后验收',vid,instruction+'复看已完成，本次直接采用或局部退回。',
                                                        material,validate,stage=stage)
            acceptance['localReview']=opinions

        answer = normalize_reminder_edits(answer)
        if prompt_checks:
            answer = imageproof.editable_ruling(answer, decision="adopt")
            imageproof.record_ruling(self, prompt_checks, answer, vid, ruling_basis)
        if stage == 'plan' and answer['action'] == 'revise':
            from .planwriting import estimated_retime
            if not any(answer.get(k) for k in ('referenceOps','localEdit','reminderEdits','wholeSegments')) and estimated_retime(
                    answer['reason'],answer.get('shotFields'),answer.get('segmentFields')):
                answer = dict(action='adopt',reason='沿用已采用镜长，排除文字估时或非整秒要求：'+answer['reason'])
        reason=publishreview.repair_reason(answer) if stage=='publish' and answer['action']=='revise' else answer['reason']
        detail=dict(versionId=vid,review=review,decision=answer['action'],segments=answer.get('segments',[]))
        if creative_script and answer['action'] == 'adopt':
            card = spcreative.clean(answer.get('creative'))
            if card:
                detail.update(creativeScript=creative_script, creative=card)
        if stage in ('asset_design','plan') and (answer.get('reminderEdits') or answer.get('reminderEdit')
                or answer.get('sceneNoteEdits') or any(isinstance(e,dict) and e.get('field')==localrevision.NOTES
                    for e in (answer['localEdit'] if isinstance(answer.get('localEdit'),list) else [answer.get('localEdit')]))):
            detail['registrationBasis']=registration_basis
        if stage == 'asset_design' and answer['action']=='adopt' and answer.get('noteAssignments'):
            assetnoteexpert.keep_assignments(self,eid,vid,answer['noteAssignments'],cid,
                                             expected_report=note_basis['reportVersionId'])
            detail['noteAssignments']=answer['noteAssignments']
        if stage == 'plan' and answer.get('sceneNoteEdits'):
            detail['sceneNoteEdits'] = answer['sceneNoteEdits']
            detail['sceneReasons'] = answer['sceneReasons']
        if marketing and stage == 'asset_design' and answer['action'] == 'adopt' and answer.get('skuHandoff'):
            detail['skuHandoff'] = answer['skuHandoff']
        if answer.get('manuscriptScope') and stage in manuscriptscope.STAGES:
            fields_catalog = manuscriptscope.catalog(stage, version['content'])
            normalized_scope = manuscriptscope.normalize_scope(answer['manuscriptScope'], fields_catalog)
            if not manuscriptscope.validate(normalized_scope, fields_catalog):
                detail['manuscriptScope'] = manuscriptparts.refine(
                    stage, version['content'], normalized_scope, reason, answer.get('anchors'))
        explicit_shots = stage == 'plan' and answer.get('shotFields')
        if isinstance(answer.get('localEdit'), dict) and not explicit_shots:
            detail['localEdit'] = answer['localEdit']
        if stage == 'asset_design' and answer.get('assetIds'):
            detail['assetIds'] = list(dict.fromkeys(answer['assetIds']))
        if isinstance(answer.get('localEdit'), list):
            _det_assets = [x['id'] for x in answer['localEdit'] if stage == 'asset_design' and isinstance(x, dict) and x.get('field') == 'assets' and isinstance(x.get('id'), str)]
            _det_rems = [x for x in answer['localEdit'] if not (stage == 'asset_design' and isinstance(x, dict) and x.get('field') == 'assets')]
            if _det_assets:
                detail['assetIds'] = list(dict.fromkeys(_det_assets))
            if _det_rems:
                detail['reminderEdits'] = _det_rems
        elif answer.get('reminderEdits'):
            detail['reminderEdits'] = list(answer['reminderEdits'])
        if explicit_shots:
            detail['shotFields'] = explicit_shots
            if answer.get('requiredShotFields'):
                detail['requiredShotFields'] = answer['requiredShotFields']
        if stage == 'plan' and answer.get('segmentFields'):
            detail['segmentFields'] = answer['segmentFields']
        if stage == 'plan' and answer.get('segmentDurations'):
            detail['segmentDurations'] = answer['segmentDurations']
        if stage == 'plan' and answer.get('wholeSegments'):
            detail['wholeSegments'] = answer['wholeSegments']
        if stage=='publish':
            detail.update(publishReviewProtocol=publishreview.PROTOCOL,fixes=answer.get('fixes',[]))
        if stage=='plan' and answer.get('referenceOps'):
            detail.update(referenceOps=referenceops.resolve(answer,reference_candidates,version['content']),
                          referenceBasis={s['id']:referenceops.shot_basis(s) for s in version['content']['shots']},
                          manuscriptChange=answer['manuscriptChange'],referencePlanBase=self._continuous_record(cid)['cursor']['base'].get('plan'))
        if stage in ('story','script') and isinstance(answer.get('anchors'),list):
            detail['anchors']=[a for a in answer['anchors'] if isinstance(a,str) and a.strip()]
        if stage=='stress':
            detail['reportFields']=answer.get('reportFields',[])
            if answer.get('retellingScenes'):
                detail['retellingScenes']=answer['retellingScenes']
            detail['reportProtocol']=1
            detail['basis']={k:v for k,v in self._continuous_record(cid)['cursor']['base'].items() if k in STAGES[:-1]}
            if answer.get('issueDecisions'):
                detail['issueDecisions']=answer['issueDecisions']
        if revision:detail['acceptance']=acceptance
        if stage=='plan' and (detail.get('referenceOps') or (detail.get('acceptance') or {}).get('bindingExecution')):
            decision_id=referenceops.record_order(self,cid,vid,reason,detail)
        elif stage=='stress':
            with transaction(self.db_path) as db:
                def record_ruling():
                    ident=new_id()
                    db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                               (ident,cid,eid,stage,'expert_judgment',vid,reason,dumps(detail),self.clock()))
                    return ident
                decision_id=self._command(db,f'{cid}:report-ruling:{vid}:{ruling_basis}',
                                          'report_ruling',[vid,answer],record_ruling)
        else:
            decision_id=self._continuous_log(cid,stage,'expert_judgment',vid,reason,detail)
            # A previously adopted script can receive its first final review after 06 is skipped.
            if stage == 'script' and detail.get('creative'):
                with transaction(self.db_path) as db:
                    if adopted(db, eid).get('script') == vid and spcreative.skipped(db, eid):
                        spcreative.record(db, eid, vid, None, detail['creative'])
        if stage == 'asset_design' and self._continuous_record(cid)['cursor'].get('resumeProductDraft'):
            self._continuous_cursor(cid, resumeProductDraft=None)
        if answer['action'] in ('revise','revise_report'):
            chosen_segments = answer.get('segments') if ids else None
            raw_local = answer.get('localEdit')
            chosen_local_edit = None if isinstance(raw_local, list) else raw_local
            chosen_pending_reminder = answer.get('reminderEdit')
            list_assets = [x for x in raw_local if stage == 'asset_design' and isinstance(x, dict) and x.get('field') == 'assets'] if isinstance(raw_local, list) else []
            chosen_pending_reminders = [x for x in raw_local if x not in list_assets] if isinstance(raw_local, list) else []
            if answer.get('reminderEdits'):
                chosen_pending_reminders.extend(answer['reminderEdits'])
            # Mixed revision normalization: never drop body edits or referenceOps when a reminder localEdit is also present.
            if (stage == 'plan' and chosen_local_edit
                    and chosen_local_edit.get('field') == localrevision.NOTES
                    and (chosen_segments or (answer.get('referenceOps') and answer.get('manuscriptChange') is False))):
                if chosen_local_edit not in chosen_pending_reminders:
                    chosen_pending_reminders.append(chosen_local_edit)
                chosen_local_edit = None
            if explicit_shots:
                chosen_local_edit = None
            chosen_asset_ids = None
            if stage == 'asset_design':
                asset_ids = detail.get('assetIds') or []
                if asset_ids:
                    chosen_asset_ids = list(asset_ids)
                    if len(list_assets) == 1 and chosen_local_edit is None:
                        chosen_local_edit = list_assets[0]
                if asset_ids and chosen_local_edit and chosen_local_edit.get('field') == localrevision.NOTES:
                    if chosen_local_edit not in chosen_pending_reminders:
                        chosen_pending_reminders.append(chosen_local_edit)
                    chosen_local_edit = dict(field='assets', id=asset_ids[0]) if len(asset_ids) == 1 else None
            if chosen_pending_reminder and chosen_pending_reminders:
                if chosen_pending_reminder not in chosen_pending_reminders:
                    chosen_pending_reminders.insert(0, chosen_pending_reminder)
                chosen_pending_reminder = None
            prompt_notes_only = (
                stage == 'prompts' and (
                    (chosen_local_edit or {}).get('field') == 'notes'
                    or (isinstance(answer.get('manuscriptScope'), dict) and set(answer['manuscriptScope']) == {'notes'})
                    or (bool(issues) and all(
                        json.loads(i['loc']).get('field') == 'notes'
                        or re.search(r'(?<![A-Za-z_])notes(?![A-Za-z_])', json.loads(i['loc']).get('anchor', ''), re.I)
                        for i in issues
                    ))
                )
            )
            self._continuous_problem(cid,reason,stage=stage,repair_base=vid,segments=chosen_segments,
                                     notes_only=prompt_notes_only,
                                     expert_revision=True,repair_decision=decision_id,local_edit=chosen_local_edit,
                                     pending_reminder=chosen_pending_reminder,
                                     pending_reminders=chosen_pending_reminders or None,
                                     asset_ids=chosen_asset_ids)
        if review and (gate.get('blocking') or gate.get('unresolved')):
            # Scope the disposition to the exact reviewed manuscript and pass.
            self._continuous_checkpoint(cid)
            with transaction(self.db_path) as db:
                latest=db.execute("SELECT id FROM review WHERE version_id=? AND coalesce(scope,'')='' ORDER BY pass_no DESC LIMIT 1",(vid,)).fetchone()
                if not latest or latest[0]!=review['id']:
                    raise UserChange()
                for issue_id in gate['blocking']+gate['unresolved']:
                    inserted=db.execute("INSERT INTO waiver(id,issue_id,version_id,reason,created_at) VALUES(?,?,?,?,?) ON CONFLICT(issue_id,version_id) DO NOTHING",
                                        (new_id(),issue_id,vid,reason,self.clock())).rowcount
                    if inserted:
                        db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                                   (new_id(),cid,eid,stage,'waive',issue_id,reason,dumps(dict(versionId=vid,reviewId=review['id'])),self.clock()))
        return answer['reason']

    def _check_delivery_images(self,cid,stage,segments,version):
        from .images import image_size
        checked=set()
        for segment,entry in segments.items():
            for ref in entry.get('refs',[]):
                vid=ref.get('assetVersionId')
                if not vid or vid in checked or ref.get('kind')!='image':continue
                try:
                    if image_size(self.asset_bytes(vid)) is None:
                        raise ValueError('图片无法解码')
                except (ValueError,OSError,Rejected) as exc:
                    self._continuous_cursor(cid,stage=stage,phase="repair")
                    self._continuous_problem(cid,f"{segment} · {ref.get('label',vid)} · {exc}",repair_base=version,segments=[segment])
                checked.add(vid)

    def _continuous_adopt(self,cid,stage,vid,*,registration_only=False):
        self._continuous_checkpoint(cid)
        art = self._continuous_art(self._continuous_record(cid)['episode_id'], stage)
        if not registration_only and self._release_effective_manuscript(cid, art, candidate=vid):
            return
        self._inspect_manuscript(cid,vid)
        original=vid
        if stage=='plan':
            vid=self._prepare_board_candidate(cid,self._continuous_record(cid)['episode_id'],vid)
            if vid!=original:self._inspect_manuscript(cid,vid)
        vid=self._continuous_prepare_supplements(cid,stage,vid)
        if stage=='prompts' and vid!=original:
            vid=self._continuous_shot_observations(cid,vid)
            vid=self._continuous_prompt_checks(cid,vid)
        value=self._continuous_checkpoint(cid); eid=value['episode_id']; cursor=value['cursor']
        art=self._continuous_art(eid,stage)
        version=next(v for v in art['versions'] if v['id']==vid)
        if stage in ('asset_design','plan') and vid!=art['adopted_version_id']:
            with connect(self.db_path) as db:
                scoped=localrevision.local_manifest(self,db,vid)
                if scoped.get('localEdit'):
                    try:
                        localrevision.check_adoption(self,db,art,vid,art['adopted_version_id'])
                    except Conflict:
                        prior=art['adopted_version_id'] or scoped['baseVersionId']
                        goal=row(db,'SELECT goal FROM task t JOIN run r ON r.task_id=t.id WHERE r.id=?',version['source_run_id'])['goal']
                        self._continuous_cursor(cid,ignoredVersions=list(dict.fromkeys([*cursor.get('ignoredVersions',[]),vid])),localImpactCandidate=None)
                        self._continuous_problem(cid,goal,stage=stage,repair_base=prior,expert_revision=True,local_edit=scoped['localEdit'])
        if stage=='story':
            errors=check_story(version['content'])
            if value['target_stage']=='delivery' and not str(version['content'].get('title','')).strip():
                errors.append('故事稿须提供 title 标题')
            if errors: self._continuous_problem(cid,'；'.join(errors),repair_base=vid)
        note_errors=self._manuscript_structure_errors(stage,version['content'])
        if stage=='plan' and not note_errors and not self.adoption_gate(vid)['formatErrors']:
            working=dict(episode=eid,version=vid,base=art['adopted_version_id'])
            token=workflow.binding_candidate.set(working)
            try:
                with connect(self.db_path) as db:
                    edit=db.execute("SELECT o.detail FROM ai_decision e JOIN ai_decision o ON o.id=json_extract(e.detail,'$.orderId') WHERE e.ref=? AND json_extract(e.detail,'$.recordKind')='reference_edit' AND e.reverted_at IS NULL ORDER BY e.rowid DESC LIMIT 1",(vid,)).fetchone()
                    binding_only=bool(edit and not json.loads(edit[0]).get('textRevised'))
                inherited_review = revisionreview.prepare(self,cid,stage,vid)
                if (inherited_review and inherited_review[0].get('bindingExecution')
                        and not inherited_review[0]['manuscriptChanged']
                        and inherited_review[1].get('orderId','').startswith(cid+':registration:')):
                    binding_only = True
                affected = set(inherited_review[0]['sourceOnly'] + inherited_review[0]['manuscriptChanged']) if inherited_review else None
                if affected and not binding_only:
                    self._continuous_cast(cid,segments=affected)
                    self._continuous_empty_scene_bindings(cid,segments=affected)
                    grids=self._grid_artwork(cid,eid,working['version'],segments=affected)
                    if grids:
                        self._review_board_grids(cid,eid,working['version'],grids)
                if not binding_only and affected is None:
                    self._continuous_cast(cid)
                    self._continuous_required_bindings(cid)
                    self._continuous_empty_scene_bindings(cid)
                    self._continuous_products(cid)
                    grids=self._grid_artwork(cid,eid,working['version'])
                    self._review_board_grids(cid,eid,working['version'],grids)
                vid=working['version']
                from .promptdraft import draft
                try:
                    bound=draft(self,eid,bindings_only=True,segments=affected)['segments']
                except PromptBindingRequired as exc:
                    bound=promptbindings.repair_scaffold(self,cid,eid,exc,segments=affected)['segments']
                self._check_delivery_images(cid,stage,bound,vid)
            finally:
                workflow.binding_candidate.reset(token)
            version=next(v for v in self._continuous_art(eid,stage)['versions'] if v['id']==vid)
            note_errors=self._manuscript_structure_errors(stage,version['content'])
        gate=self.adoption_gate(vid)
        gate['formatErrors'].extend(note_errors)
        prompt_missing_segments = []
        if stage=='prompts':
            self._check_delivery_images(cid,stage,version['content']['segments'],vid)
            prod_detail, prompt_missing_segments = self._verify_prompt_product_placements(cid, eid, version['content'])
            if prod_detail is not None:
                gate['formatErrors'].append(f'商品入景覆盖不足（{prod_detail}）：须同时有当前镜头记录、必用标记和候选提示词引用')
        skips_diagnosis=False
        if stage=='script':
            with connect(self.db_path) as db:
                skips_diagnosis=bool(db.execute("SELECT 1 FROM optional_stage_choice WHERE episode_id=? AND stage='stress' AND reason<>''",(eid,)).fetchone())
        needs_review=workflow.needs_manuscript_review(stage,skips_diagnosis=skips_diagnosis)
        if gate['formatErrors']:
            only_product_missing_ref = (
                stage == 'prompts'
                and bool(prompt_missing_segments)
                and len(gate['formatErrors']) == 1
            )
            self._continuous_cursor(cid,stage=stage,phase='repair')
            self._continuous_problem(
                cid,
                '；'.join(gate['formatErrors']),
                repair_base=vid,
                segments=prompt_missing_segments if only_product_missing_ref else None,
            )
        revision=None
        if needs_review and not gate.get('revisionAcceptance'):
            revision=revisionreview.prepare(self,cid,stage,vid)
        if needs_review and gate['review'] is None and not gate.get('revisionAcceptance') and revision is None:
            self._continuous_cursor(cid,stage=stage,phase='plan_review' if stage=='plan' else 'review',judgmentKind=None)
            self._continuous_submit_review(cid, vid, f'{cid}:adoption-review:{vid}')
            cursor=self._continuous_checkpoint(cid)['cursor']
            gate.update({key:val for key,val in self.adoption_gate(vid).items() if key!='formatErrors'})
            if gate.get('bindingPending'):
                revision=revisionreview.prepare(self,cid,stage,vid)
        review_item=None
        if stage=='script' and cursor.get('planId'):
            with connect(self.db_path) as db:
                step=db.execute("SELECT r.manifest_relpath FROM version v JOIN repair_run rr ON rr.run_id=v.source_run_id "
                                "JOIN run r ON r.id=rr.run_id WHERE v.id=? AND rr.plan_id=?",(vid,cursor['planId'])).fetchone()
                if step:
                    manifest,_=self.store.load_manifest(step[0])
                    review_item=manifest.get('repairStep')
        within_diagnosis=bool(review_item and review_item.get('action')=='revise' and review_item.get('planId')==cursor.get('planId'))
        if (revision and registration_only and not revision[0].get('sourceOnly') and
                not revision[0].get('manuscriptChanged') and not revision[0].get('referenceDrifts') and
                revision[1].get('orderId','').startswith(cid + ':registration:')):
            self._continuous_log(cid,stage,'expert_judgment',vid,'登记已按原裁决完成，沿用原首审',
                                 dict(decision='adopt',acceptance=revision[1]))
        elif revision:
            self._stage_ruling(cid,stage,version,gate,revision)
        elif not registration_only and not within_diagnosis and not gate.get('revisionAcceptance') and (stage!='prompts' or gate['blocking'] or gate['unresolved']):
            self._stage_ruling(cid,stage,version,gate)
        cursor=self._continuous_checkpoint(cid)['cursor']
        user_change=stage in cursor.get('userDrafts',{})
        previous=cursor['base'].get(stage)
        if stage=='plan' and art['adopted_version_id']==vid:
            checked=self.adoption_gate(vid)
            if not checked.get('revisionAcceptance') or not checked['adoptable']:
                raise Rejected('当前分镜的引用修订尚未验收完成')
            result=dict(adoptedVersionId=vid)
        else:
            result=self._adopt(art['id'],vid,previous,f'{cid}:adopt:{vid}',False,actor='ai',continuous_id=cid)
        if user_change:
            self._continuous_log(cid,stage,'apply_user_change',vid,'按你的修改要求采用新稿',dict(previousVersionId=previous,versionId=vid))
        if stage=='story' and value['target_stage']=='delivery':
            title=version['content'].get('title')
            if title:
                with transaction(self.db_path) as db:db.execute("UPDATE episode SET title=? WHERE id=? AND title=''",(title,eid))
        cursor['base'][stage]=vid
        cursor.get('userDrafts',{}).pop(stage,None)
        cursor.get('recoveredDrafts',{}).pop(stage,None)
        if result.get('runId'): cursor['queue'].append(result['runId'])
        self._continuous_update(cid,cursor=cursor)

        self._continuous_confirm_supplements(cid,stage)

    def _continuous_create(self,cid,stage,goal=None,base=None,auto=False,readonly=False,prompt_images=None,format_repair=False,rebuild=False,prompt_segments=None,prompt_notes_only=False,plan_segments=None,repair_decision=None,command_id=None,local_edit=None,manuscript_scope=None,optional_fields=()):
        value=self._continuous_checkpoint(cid); eid=value['episode_id']
        art=self._continuous_art(eid,stage)
        with connect(self.db_path) as db:
            baseline=adopted(db,eid)
            plan={**self._kickoff(db,eid)['executor_plan'],**self._stage_executors(db,eid,stage)}
        self._continuous_cursor(cid,stage=stage,phase='readonly' if readonly else 'draft',base=baseline)
        executor={role:plan[role] for role in ('create','review')}
        if stage=='stress': executor['create']=plan['review']
        if readonly and stage=='stress': executor['create']=self.episode_expert(eid)
        instruction=goal or (value['cursor'].get('storyGoal') if stage=='story' else None) or workflow.CONTINUOUS_GOALS[stage]
        from . import manuscriptscope
        if base and not readonly and not local_edit and stage in manuscriptscope.STAGES and not manuscript_scope and not (stage=='stress' and repair_decision):
            doc=self._continuous_version(base)
            fields=manuscriptscope.catalog(stage,doc)
            if repair_decision:
                with connect(self.db_path) as db:
                    saved=db.execute('SELECT detail FROM ai_decision WHERE id=? AND ref=?',(repair_decision,base)).fetchone()
                detail=json.loads(saved[0]) if saved else {}
                manuscript_scope=detail.get('manuscriptScope')
                if stage=='publish' and detail.get('fixes'):
                    from .publishreview import repair_scope
                    try:
                        manuscript_scope=repair_scope(detail['fixes'],doc)
                    except ValueError:
                        # Legacy ambiguous instructions still need the existing local locator.
                        manuscript_scope=None
            manuscript_scope=manuscript_scope or manuscriptscope.explicit_scope(instruction,fields)
            if not manuscript_scope:
                raw_scope,_=self._continuous_bounded_json(cid,'当前稿局部定位',base,
                    '根据问题定位要修改的字段。reply 只交 JSON 对象，只包含实际要改的字段（未选中的字段不要写入，不要附带空数组或无关字段）：条目字段填点名条目编号数组，普通文本字段用 null。禁止选无关条目。',
                    dict(version=base,problem=instruction,fields=fields),
                    lambda a:manuscriptscope.validate(a,fields),stage=stage)
                manuscript_scope = manuscriptscope.normalize_scope(raw_scope, fields)
        if stage=='plan' and base and not readonly and not local_edit and not plan_segments:
            from .planwriting import revision_locations
            board=self._continuous_version(base)
            if board.get('shots'):
                plan_segments,excluded,_=revision_locations(board,instruction)
                if not plan_segments:
                    catalog={v['id']:v.get('purpose','') for v in board['segments'] if v['id'] not in excluded}
                    if not catalog:
                        raise Rejected('参考或排除的分镜段不属于本次改稿范围')
                    answer,_=self._continuous_bounded_json(cid,'分镜局部定位',base,
                        '根据修改意见定位当前候选的具体段，返回 {"segments":["段号"]}。',
                        dict(version=base,instruction=instruction,segments=catalog),lambda a:
                        [] if isinstance(a,dict) and isinstance(a.get('segments'),list) and a['segments']
                        and all(isinstance(i,str) and i in catalog for i in a['segments']) else ['请选择实际涉及的段号'],stage='plan')
                    plan_segments=answer['segments']
        if stage=='plan' and not readonly and not local_edit:instruction+='\n每个镜头给出 visibleRoles（实际可见角色编号数组）和 propStates（道具状态对象）；空景用空数组，没有道具状态用空对象。按段选择 flex 或 grid；grid 段在 segments 中写 gridPrompt 和九项 cells，每项含本段 shotId 与 visual，不写素材版本编号。'
        if stage=='story' and value['target_stage']=='delivery':instruction+='\n故事稿须同时填写 title 标题。'
        if repair_decision and not command_id:
            # One expert order can have several scoped writing steps. Recover a
            # submitted step from its receipt even if the current model changed.
            legacy=f'{cid}:ordered-repair:{repair_decision}'
            step=fingerprint([stage,base,instruction,local_edit,plan_segments])
            command_id=f'{legacy}:{step}'
            with connect(self.db_path) as db:
                receipt=db.execute("SELECT result FROM command WHERE command_id=? AND kind='create_task'",(command_id,)).fetchone()
                if not receipt:
                    prior=db.execute("""SELECT c.result,t.goal,r.base_version_id,r.manifest_relpath
                        FROM command c JOIN run r ON r.id=json_extract(c.result,'$.runId')
                        JOIN task t ON t.id=r.task_id WHERE c.command_id=? AND c.kind='create_task'""",(legacy,)).fetchone()
                    if prior and prior['goal']==instruction and prior['base_version_id']==base:
                        manifest,_=self.store.load_manifest(prior['manifest_relpath'])
                        if manifest.get('localEdit')==local_edit and manifest.get('planSegments')==plan_segments:
                            receipt=prior
            if receipt:
                job=json.loads(receipt['result'])
                self._continuous_cursor(cid,taskId=job['taskId'])
                self._continuous_execute(cid,job['runId'])
                return job
        prompt_order=value['cursor'].get('nextRepair') if stage=='prompts' and not readonly else None
        if prompt_order and prompt_order['stage']!='prompts':prompt_order=None
        prior_job=None
        if prompt_order and not command_id:
            command_id=f'{cid}:prompt-repair:'+fingerprint([prompt_order,instruction,base,prompt_segments,prompt_notes_only])
            with connect(self.db_path) as db:
                receipt=db.execute("SELECT result FROM command WHERE command_id=? AND kind='create_task'",(command_id,)).fetchone()
                if receipt:prior_job=json.loads(receipt['result'])
        if base and not readonly and not command_id:
            command_id=f'{cid}:local:'+fingerprint([stage,base,instruction,local_edit,manuscript_scope,plan_segments,
                                                     prompt_segments,prompt_notes_only,*optional_fields])
        submit=partial(self.create_task,eid,stage,instruction,automatic_run=cid,continuous_report=cid if stage=='stress' and not readonly and not base else None,auto_revise=auto,executor=executor,
                             **({'optional_fields':optional_fields} if optional_fields else {}),
                             repair_decision=repair_decision,**({'manuscript_scope':manuscript_scope} if manuscript_scope else {}),**({'local_edit':local_edit} if local_edit else {}),creation_role='expert' if readonly and stage=='stress' else 'review' if stage=='stress' else None,
                             base_version_id=base,**({"prompt_segments":prompt_segments,"prompt_notes_only":prompt_notes_only} if prompt_segments or prompt_notes_only else {}),**({"plan_segments":plan_segments} if plan_segments else {}),prompt_images=((not readonly) if prompt_images is None else prompt_images) if stage=='prompts' else None,discussion_only=readonly,workspace_revision=art['revision'] if art and readonly else None,
                             command_id=command_id or f'{cid}:create:{new_id()}',**({'rebuild':True} if rebuild else {}))
        try:
            job=prior_job or submit()
        except PromptBindingRequired as exc:
            if stage!='prompts':raise
            self._continuous_cursor(cid,promptBindingRecovery=dict(plan=exc.plan_version,order=prompt_order))
            promptbindings.repair_scaffold(self,cid,eid,exc,segments=prompt_segments)
            self._continuous_checkpoint(cid)
            self._continuous_cursor(cid,promptBindingRecovery=None,stage=stage,phase='readonly' if readonly else 'draft')
            job=submit()
        if job.get('effectiveLimit'):
            self._release_effective_manuscript(cid, self._continuous_art(eid, stage))
            raise UserChange()
        if prompt_order:
            queue=self._continuous_record(cid)['cursor']['queue']
            self._continuous_cursor(cid,taskId=job['taskId'],nextRepair=None,queue=list(dict.fromkeys([*queue,job['runId']])))
        else:self._continuous_cursor(cid,taskId=job['taskId'])
        self._continuous_execute(cid,job['runId'])
        return job

    def _written_candidate(self,job):
        with connect(self.db_path) as db:
            linked = {job['runId']}
            version = None
            for run in db.execute('SELECT r.id,r.reason,v.id AS version FROM run r LEFT JOIN version v ON v.source_run_id=r.id WHERE r.task_id=? ORDER BY r.rowid',(job['taskId'],)):
                if run['id'] in linked:
                    linked.update((run['reason'] or '').split(' → 已重试为 ')[1:])
                    if run['version']:
                        version=run['version']
        if not version:
            raise Rejected('本次写稿任务尚未生成可验收的候选稿')
        return version

    def _prepare_board_candidate(self,cid,eid,vid):
        from . import productionnotes
        from .planwriting import shooting_segments
        with connect(self.db_path) as db:
            version=row(db,'SELECT artifact_id,content FROM version WHERE id=?',vid)
            doc=json.loads(version['content'])
            expected=shooting_segments(self._adopted_content(db,eid,'script'))
            kept=productionnotes.current_board_records(db,eid,doc)
        if kept!=doc.get('productionNoteResponses',[]):
            saved=self._save_manual(version['artifact_id'],vid,dict(productionNoteResponses=kept),
                f'{cid}:board-report:{vid}:{fingerprint(kept)}','combined',
                '沿用分镜正文，旧报告已失效的登记留存原版',same_edition=True,continuous_id=cid)
            vid=saved['versionId']
        existing={s['id'] for s in doc.get('segments',[])}
        missing=[s['id'] for s in expected if s['id'] not in existing]
        if missing and existing and existing.issubset({s['id'] for s in expected}):
            job=self._continuous_create(cid,'plan','只补当前剧本中缺失的拍摄段。已有镜头原样保留。',
                base=vid,plan_segments=missing,command_id=f'{cid}:board-missing:{vid}:{fingerprint(missing)}')
            vid=self._written_candidate(job)
        return vid

    def _release_effective_manuscript(self, cid, art, *, candidate=None, failed=None, queued=None):
        if not art:
            return False
        retiring = failed or queued
        with cursor_lock(cid), transaction(self.db_path) as db:
            selected = effectiveversions.release(self, db, cid, art, candidate=candidate, failed=failed)
            if not selected:
                return False
            if retiring:
                # Persist the decision and consume its writer together. In 07, adoption
                # can need another run; it must start outside this execution frame.
                current = row(db,'SELECT state,cursor FROM continuous_run WHERE id=?',cid)
                cursor = json.loads(current['cursor'])
                if current['state'] != 'running':
                    raise Halt()
                if cursor.get('pendingUserChange') or cursor['queue'][:1] != [retiring]:
                    raise UserChange()
                if queued:
                    if row(db,'SELECT status FROM run WHERE id=?',queued)['status'] != 'queued':
                        raise UserChange()
                    self._finish(queued,'stopped',reason='本轮已有有效放行记录',db=db)
                effectiveversions.handoff(cursor, retiring, art['stage'], selected)
                db.execute('UPDATE continuous_run SET cursor=?,updated_at=? WHERE id=?',
                           (dumps(cursor),self.clock(),cid))
        if retiring and art['stage'] == 'asset_design':
            raise UserChange()
        if selected != art['adopted_version_id']:
            value = self._continuous_checkpoint(cid)
            self._adopt(art['id'], selected, value['cursor']['base'].get(art['stage']),
                        f'{cid}:adopt-effective:{selected}', False, actor='ai', continuous_id=cid)
        cursor = self._continuous_record(cid)['cursor']
        completed = dict(pendingAssetRelease=None) if art['stage']=='asset_design' and cursor.get('pendingAssetRelease') else {}
        self._continuous_cursor(cid, base=dict(cursor['base'], **{art['stage']:selected}), nextRepair=None, **completed)
        return True

    def _continuous_stage(self,cid,stage):
        value=self._continuous_record(cid); eid=value['episode_id']; cursor=value['cursor']
        art=self._continuous_art(eid,stage)
        pending=None
        for candidate in reversed(art['versions'] if art else []):
            if candidate['id']==art['adopted_version_id']:
                break
            registered = (stage == 'asset_design' and candidate['id'] in cursor.get('ownedVersions', [])
                          and localrevision.reminder_copy(candidate))
            if (registered or candidate.get('source_run_id') in cursor['ownedRuns']) and candidate['id'] not in cursor.get('ignoredVersions',[]):
                pending=candidate
                break
        if stage == 'asset_design' and cursor.get('resumeProductDraft'):
            pending=next(v for v in art['versions'] if v['id']==cursor['resumeProductDraft'])
        if cursor.get('userDrafts',{}).get(stage) and art:
            pending=next(v for v in art['versions'] if v['id']==cursor['userDrafts'][stage])
        if not pending and stage=='plan' and cursor.get('resumePlanBase') and art and not art['adopted_version_id']:
            pending=art['versions'][-1] if art['versions'] else None
        if self._release_effective_manuscript(cid, art, candidate=pending['id'] if pending else None):
            return
        if not pending and art and art['adopted_version_id']:
            return
        if not pending:
            self._continuous_create(cid,stage)
        art=self._continuous_art(eid,stage); version=pending or art['versions'][-1]
        self._inspect_manuscript(cid,version['id'])
        prepared=self._continuous_prepare_supplements(cid,stage,version['id'])
        if prepared!=version['id']:
            art=self._continuous_art(eid,stage)
            version=next(v for v in art['versions'] if v['id']==prepared)
        if stage=='plan':
            prepared=self._prepare_board_candidate(cid,eid,version['id'])
            if prepared!=version['id']:
                self._inspect_manuscript(cid,prepared)
                version=next(v for v in self._continuous_art(eid,stage)['versions'] if v['id']==prepared)
            fixed=self.repair_plan_order(eid,version['id'],f'{cid}:system-plan-order:{version["id"]}')
            if fixed.get('changed'):
                self._continuous_cursor(cid,ownedVersions=[*self._continuous_record(cid)['cursor'].get('ownedVersions',[]),fixed['versionId']])
                version=next(v for v in self._continuous_art(eid,stage)['versions'] if v['id']==fixed['versionId'])
        note_errors = self._manuscript_structure_errors(stage,version['content'])
        errors=list(version['gate']['formatErrors'])+note_errors+(check_story(version['content']) if stage=='story' else [])
        if stage=='story' and value['target_stage']=='delivery' and not str(version['content'].get('title','')).strip():errors.append('故事稿须提供 title 标题')
        if stage in ('script','plan'):
            from .shooting import writing_problems
            script_art=self._continuous_art(eid,'script')
            script=self._continuous_version(script_art['adopted_version_id']) if script_art and script_art['adopted_version_id'] else None
            errors.extend(writing_problems(stage,version['content'],script))
        if errors:
            job=self._continuous_create(cid,stage,('按结构错误修正：'+'；'.join(errors)+'。直接提交修正字段。先从当前稿提取已有内容，'
                '如正文已有标题则提取标题，角色资料已有则整理成表并保留额外列。沿用原文事实、情节与其他条目，'
                '只补确实缺失的信息；未涉及的字段从基版继承。'),version['id'],format_repair=True)
            corrected=self._written_candidate(job)
            version=next(v for v in self._continuous_art(eid,stage)['versions'] if v['id']==corrected)
        self._continuous_adopt(cid,stage,version['id'])

    def _continuous_repair(self,cid,pid):
        with transaction(self.db_path) as db:
            self._migrate_repair(db,pid)
            state=row(db,'SELECT state FROM repair_plan WHERE id=?',pid)['state']
        if state!='open':return state
        self._continuous_cursor(cid,planId=pid,stage='stress',phase='repair')
        previous=None
        while True:
            self._continuous_execute(cid)
            with connect(self.db_path) as db:
                plan=dict(row(db,'SELECT * FROM repair_plan WHERE id=?',pid))
            if plan['state']!='open': return plan['state']
            if plan['steps']==previous:
                # An unchanged completed child cannot advance by being executed again.
                self._continuous_cursor(cid,planId=None)
                self._continuous_problem(cid,'返修计划没有登记子步骤结果：'+pid)
            previous=plan['steps']
            step=next(s for s in json.loads(plan['steps']) if s['state']!='done')
            self._continuous_cursor(cid,stage='stress',phase='repair')
            if step['state']=='adopt':
                self._continuous_adopt(cid,step['stage'],step['versionId'])
            elif step['state']=='running':
                self._continuous_execute(cid,step['runId'])
            else:
                job=self.advance_repair_plan(pid,f'{cid}:repair:{new_id()}')
                self._continuous_execute(cid,job.get('runId'))

    def _advance_continuous(self,cid):
        guard=cursor_lock(cid)
        with guard:
            if cid in self._continuous_wake_pending:
                self._continuous_wake_pending[cid]=True
                return self._continuous_record(cid)
            self._continuous_wake_pending[cid]=False
        try:
            while True:
                try:
                    result=self._run_continuous(cid)
                except UserChange:
                    continue
                with guard:
                    current=self._continuous_record(cid)
                    if current['state']=='running' and self._continuous_wake_pending[cid]:
                        self._continuous_wake_pending[cid]=False
                        continue
                    if current['state'] in ('done','cancelled'):
                        self._continuous_cursor(cid,blocks=[],wakeCounts={},autoScope=None)
                    self._continuous_wake_pending.pop(cid)
                    return result
        except BaseException:
            with guard:
                self._continuous_wake_pending.pop(cid,None)
            raise

    def _run_continuous(self,cid):
        try:
            value=self._continuous_checkpoint(cid); eid=value['episode_id']
            if value.get('mode')!='fix':
                cursor=value['cursor']
                completed=[PROGRESS.index(s) for s,v in cursor.get('base',{}).items() if v and s in PROGRESS]
                if completed and max(completed)>production_position(cursor):
                    self._continuous_cursor(cid,progressStage=PROGRESS[max(completed)])
                    value=self._continuous_checkpoint(cid)
            pending = value['cursor'].get('pendingAssetRelease')
            if pending:
                if ((value.get('mode')=='fix' or production_position(value['cursor'])<=PROGRESS.index('asset_design'))
                        and self._release_effective_manuscript(cid,self._continuous_art(eid,'asset_design'),candidate=pending)):
                    raise UserChange()
                self._continuous_cursor(cid,pendingAssetRelease=None)
                raise UserChange()
            recovery=value['cursor'].get('promptBindingRecovery')
            if recovery and production_position(value['cursor'])<=PROGRESS.index('prompts'):
                pending_stage=(value['cursor'].get('nextRepair') or {}).get('stage')
                if pending_stage in PROGRESS and pending_stage!='prompts' and PROGRESS.index(pending_stage)>=production_position(value['cursor']):
                    self._expert_repair_step(cid)
                    raise UserChange()
                original_order = value['cursor'].get('nextRepair') or recovery.get('order') or {}
                promptbindings.check_current(self,cid,eid,segments=original_order.get('segments'))
                order=self._continuous_record(cid)['cursor'].get('nextRepair') or recovery.get('order')
                self._continuous_cursor(cid,promptBindingRecovery=None,nextRepair=order)
                value=self._continuous_checkpoint(cid)
            repair=value['cursor'].get('nextRepair') or {}
            target=repair.get('stage')
            if value.get('mode')!='fix' and target in PROGRESS and PROGRESS.index(target)<production_position(value['cursor']):
                current=PROGRESS[production_position(value['cursor'])]
                # A saved upstream order can contain a real, still-open editorial finding.
                # Retain the finding and discard only its obsolete destination and version.
                named_segments=repair.get('segments') or (repair.get('localEdit') or {}).get('segments') or []
                if registration_order(repair) and not named_segments:
                    self._continuous_cursor(cid,nextRepair=None)
                elif current in (*workflow.ORDER,'publish') and (repair.get('repairDecision') or named_segments):
                    order=dict(stage=current,method='patch',reason=repair['reason'])
                    if named_segments and current in ('plan','prompts'):
                        board=self._continuous_art(eid,'plan')
                        plan=next((v['content'] for v in board['versions'] if v['id']==board['adopted_version_id']),{})
                        allowed={s['id'] for s in plan.get('segments',[])}
                        order['segments']=[sid for sid in named_segments if sid in allowed]
                    if current in ('plan','asset_design') and repair.get('noteKey'):
                        order['noteKey']=repair['noteKey']
                    self._continuous_cursor(cid,nextRepair=order)
                    self._expert_repair_step(cid)
                else:
                    self._continuous_cursor(cid,nextRepair=None)
            elif repair:
                self._expert_repair_step(cid)
            if value.get('mode')=='fix':return self._run_continuous_fix(cid)
            if value['cursor'].get('phase')=='kickoff' and not self._continuous_kickoff(cid): return self._continuous_record(cid)
            value=self._continuous_checkpoint(cid)
            if production_position(value['cursor'])<=0 and value['cursor'].get('enableDirections') and not value['cursor'].get('directionDone'):
                if not self._continuous_direction(cid): return self._continuous_record(cid)
            self._continuous_settle_report_impacts(cid)
            self._continuous_execute(cid)
            if production_position(self._continuous_record(cid)['cursor'])<=PROGRESS.index('plan') and not self._image_feedback(cid):return self._continuous_record(cid)
            position=production_position(self._continuous_record(cid)['cursor'])
            if position<=PROGRESS.index('stress') and (self._continuous_record(cid)['cursor'].get('pendingStressDecision') or value['cursor'].get('planId')):
                self._continuous_stress(cid)
            for stage in STAGES:
                if PROGRESS.index(stage)<position:continue
                self._continuous_checkpoint(cid)
                art=self._continuous_art(eid,stage)
                with connect(self.db_path) as db:
                    skipped=db.execute('SELECT reason FROM optional_stage_choice WHERE episode_id=? AND stage=?',(eid,stage)).fetchone()
                if skipped and skipped[0]: continue
                cursor=self._continuous_record(cid)['cursor']
                unadopted=bool(art and art['versions'] and art['versions'][-1]['id']!=art['adopted_version_id'] and art['versions'][-1]['id'] not in cursor.get('ignoredVersions',[]) and (art['versions'][-1].get('source_run_id') in cursor['ownedRuns'] or cursor.get('externalDrafts')))
                if art and art['adopted_version_id'] and not unadopted and not cursor.get('userDrafts',{}).get(stage):
                    if cursor.get('roleProtocol') and stage=='script':
                        with connect(self.db_path) as db:
                            skip=db.execute("SELECT reason FROM optional_stage_choice WHERE episode_id=? AND stage='stress'",(eid,)).fetchone()
                        vid=art['adopted_version_id']
                        gate=self.adoption_gate(vid)
                        if skip and skip[0] and not (gate['review'] or gate.get('revisionAcceptance') or gate.get('effectiveRelease')):
                            self._continuous_cursor(cid,stage=stage,phase='review')
                            self._continuous_submit_review(cid,vid,f'{cid}:adoption-review:{vid}')
                            self._stage_ruling(cid,stage,next(v for v in art['versions'] if v['id']==vid),self.adoption_gate(vid))
                    continue
                self._continuous_stage(cid,stage)
            if position<=PROGRESS.index('stress'):
                self._continuous_stress(cid)
            if value['target_stage']=='delivery':
                cursor=self._continuous_checkpoint(cid)['cursor']
                base=cursor['base']
                finished=dict(worksheetRefs=1,plan=base.get('plan'),prompts=base.get('prompts'))
                finished_inputs=(set(cursor.get('userDrafts',{}))<={'publish'} and base.get('prompts') and base.get('plan')
                              and cursor.get('finishingReceipt')==finished)
                if not finished_inputs and position<=PROGRESS.index('prompts'):
                    if position<=PROGRESS.index('asset_design') and not self._continuous_images(cid):
                        return self._continuous_record(cid)
                    if not self._continuous_finish_stages(cid):
                        return self._continuous_record(cid)
                publication=self._continuous_art(eid,'publish')
                if position<=PROGRESS.index('publish') and (not publication or not publication['adopted_version_id'] or cursor.get('userDrafts',{}).get('publish')):
                    self._continuous_stage(cid,'publish')
                if self._continuous_prepare_handoff(cid):
                    self._continuous_delivery(cid)
            else:self._continuous_update(cid,state='done',reason='01–06 已完成')
        except UserChange:
            raise
        except RunWait:
            pass
        except Halt:
            pass
        except stressrouting.ReportLimitReached as exc:
            # The normal stage path already considered the current candidate and effective
            # releases. Never promote an ignored draft or clear other work to bypass this cap.
            self._continuous_update(cid,state='failed',reason=str(exc),choice=None)
        except localrevision.RegistrationMismatch as exc:
            # The write was rolled back. Repeating the same transaction cannot
            # fix a reproducible readback mismatch. Retain the order for resume.
            self._continuous_update(cid,state='failed',reason=str(exc),choice=None)
        except Conflict as exc:
            self._continuous_checkpoint(cid)
            cursor=self._continuous_record(cid)['cursor']
            stamp=cursor.get('userStamp',[])
            prior=cursor.get('conflictRecovery') or {}
            scope=dict(stamp=stamp,base=cursor.get('base'),stage=cursor.get('stage'),
                       phase=cursor.get('phase'),reason=str(exc))
            count=prior.get('count',0)+1 if all(prior.get(k)==v for k,v in scope.items()) else 1
            self._continuous_cursor(cid,conflictRecovery=dict(**scope,count=count))
            if count>=3:
                self._continuous_update(cid,state='failed',reason='保存状态核对后仍有冲突（未派发改稿）：'+str(exc),choice=None)
            else:
                # Reread state and retry the operation without discarding model receipts or
                # pretending a director edit occurred. Real changes are handled by checkpoint.
                raise UserChange()
        except ExecutorUnavailable as exc:
            try:self._continuous_problem(cid,str(exc),blocks=[self._recovery_block('dispatch','transient')])
            except Halt:pass
        except PromptBindingRequired as exc:
            # The failing request transaction has rolled back. Keep the queue and the original repair order.
            order=self._continuous_record(cid)['cursor'].get('nextRepair')
            self._continuous_cursor(cid,promptBindingRecovery=dict(plan=exc.plan_version,order=order if order and order['stage']=='prompts' else None))
            raise UserChange()
        except Rejected as exc:
            message=str(exc)
            if '请在素材页确认必用图的目标段' in message:
                # Older queued tasks stored only the display message. Recover only a finding confirmed on today's board.
                from . import promptdraft
                try:
                    promptdraft.draft(self,eid,bindings_only=True)
                except PromptBindingRequired as finding:
                    order=self._continuous_record(cid)['cursor'].get('nextRepair')
                    self._continuous_cursor(cid,promptBindingRecovery=dict(plan=finding.plan_version,
                        order=order if order and order['stage']=='prompts' else None))
                    raise UserChange()
                except Rejected:
                    pass
            if getattr(exc, 'system', False) or any(token in message for token in ('版本不属于该成果','版本不存在','成果不存在','请先采用本步待确认的新稿','当前步骤正在运行','本单已结束','固定角色不匹配现行角色基准','两个角色不能共用同一张身份原图','当前项目资料中没有这条记录','本集目标时长要求严格超过','请在素材页确认必用图的目标段','返修阶段无法识别','已进入后续制作','点名问题已结算','旧返修单不能重开','返修类型无效','record 须提供 response','response 只填写')):
                self._continuous_cursor(cid,nextRepair=None,queue=[])
                self._continuous_update(cid,state='failed',reason=f'内部状态校验未通过（未派发改稿）：{message}',choice=None)
            else:
                try:self._continuous_problem(cid,message)
                except Halt:pass
        except Exception as exc:
            logging.exception('Continuous production %s failed',cid)
            self._continuous_cursor(cid,blocks=[],wakeCounts={},autoScope=None,pendingBlocks=[])
            self._continuous_update(cid,state='failed',reason=f'执行中断：{type(exc).__name__}：{exc}')
        return self._continuous_record(cid)

    def _continuous_stress(self,cid):
        while True:
            value=self._continuous_checkpoint(cid); eid=value['episode_id']; cursor=value['cursor']
            work=self.stress_worklist(eid)
            if self._resume_stress_decision(cid,work):continue
            issues=[b for b in work['blockers'] if b['type']=='issue']
            if not issues:
                return
            art=self._continuous_art(eid,'stress')
            report=next(v for v in art['versions'] if v['id']==art['adopted_version_id'])
            self._inspect_manuscript(cid,report['id'])
            content=report['content']
            keys={i['id'] for i in issues}
            options={key:[o for o in content['options'] if o['issueId']==key] for key in keys}
            issue_by_id={i['id']:i for i in content['issues'] if i['id'] in keys}
            choose_candidates=any(cursor['rounds'].get(key,0)>=2 for key in keys) or any(
                not any(o.get('changesCore',True) is False for o in opts) for opts in options.values())
            with connect(self.db_path) as db:
                ruling=db.execute("SELECT reason,detail FROM ai_decision WHERE continuous_id=? AND ref=? AND kind='expert_judgment' AND reverted_at IS NULL ORDER BY rowid DESC LIMIT 1",(cid,report['id'])).fetchone()
            adoption_reason=ruling['reason'] if ruling else ''
            prior_detail=json.loads(ruling['detail']) if ruling else {}
            initial_choices=prior_detail.get('issueDecisions')
            goal=('你是本集故事审查的最终拍板专家。独立核实原文与导演要求，独审所标的严重程度只供参考。'
                  '任何一条意见均可填 "waive": true 并写明放行理由；需要修改时请选择方案。'
                  '剧情要求读字时，核实对应场次已写具体英文原文，确实缺失时只处理该场剧本，不能交给 07 编写。'
                  '继承报告采用决定中已明确的改法与落点。只在本次剧本审查的指定场次落实改法，原问题归属只作依据。'
                  '常规返修次数用完或现有方案均改变核心时，需改的条目交回候选选稿流程。'
                  'reply 为 JSON 数组，每项 issueId、waive（布尔）、optionIndex（整数或 null）、newProposal（字符串或 null）、reason（一句话）。'
                  +dumps(dict(issues=list(issue_by_id.values()),options=options,attempts=cursor['attempts'],chooseCandidates=choose_candidates)))
            def validate(answer):
                if not isinstance(answer,list) or any(not isinstance(x,dict) for x in answer):return ['决定须为对象数组']
                if sorted(x.get('issueId','') for x in answer)!=sorted(keys):return ['逐一处理本轮问题：'+dumps(sorted(keys))]
                errors=[]
                for x in answer:
                    key=x['issueId'];index=x.get('optionIndex');proposal=x.get('newProposal')
                    if type(x.get('waive',False)) is not bool:errors.append(key+' waive 须为布尔值')
                    if not isinstance(x.get('reason'),str) or not x['reason'].strip():errors.append(key+' 缺少具体理由')
                    if x.get('waive'):continue
                    if choose_candidates:continue
                    if index is None and isinstance(proposal,str) and proposal.strip():method=proposal.strip()
                    elif type(index) is int and 0<=index<len(options[key]) and options[key][index].get('changesCore',True) is False:method=options[key][index]['proposal']
                    else:
                        errors.append(key+' optionIndex 不存在或改变核心；或填写 newProposal')
                        continue
                    history=cursor['attempts'].get(key,[])
                    if cursor['rounds'].get(key,0) and history and history[-1]['result']!='待复核' and history[-1]['method']==method:errors.append(key+' 第二轮须换一种修法')
                return errors
            with connect(self.db_path) as db:
                basis=upstream_basis(db,eid)
                saved=db.execute("SELECT id,detail FROM ai_decision WHERE continuous_id=? AND ref=? AND kind='choose_option' AND reverted_at IS NULL ORDER BY created_at DESC LIMIT 1",(cid,report['id'])).fetchone()
            cached=json.loads(saved['detail']).get('choices') if saved and all(cursor['attempts'].get(k) and cursor['attempts'][k][-1]['result']=='待复核' for k in keys) else None
            legacy_choice=saved['id'] if cached and not validate(cached) else None
            script = self._continuous_art(eid, 'script')
            if self._release_effective_manuscript(cid, script):
                answer = [dict(issueId=key, waive=True, reason='剧本已按有效版本上限采用，保留原审查意见')
                          for key in sorted(keys)]
                legacy_choice = None
            elif legacy_choice:answer=cached
            elif initial_choices and prior_detail.get('basis')==basis and not any(cursor['rounds'].get(k) for k in keys) and not validate(initial_choices):
                answer=initial_choices
            else:
                answer,_=self._continuous_bounded_json(cid,'故事审查处理决定',
                    fingerprint([report['id'],sorted(keys),cursor['rounds']]),goal,
                    dict(report=report['id'],basis=basis,adoptionReason=adoption_reason,priorChoices=initial_choices,issues=list(issue_by_id.values()),options=options,
                         attempts=cursor['attempts'],chooseCandidates=choose_candidates),validate,stage='stress')
            selected={};waived={};methods={}
            for x in answer:
                key=x['issueId']
                if x.get('waive'):waived[key]=x['reason'];continue
                if choose_candidates:
                    selected[key]=None
                    continue
                index=x.get('optionIndex')
                selected[key]=dict(proposal=x['newProposal'].strip()) if index is None else index
                methods[key]=x['newProposal'].strip() if index is None else options[key][index]['proposal']
            ident=fingerprint([report['id'],basis,sorted(keys),cursor['rounds'],answer])
            self._continuous_cursor(cid,pendingStressDecision=dict(decisionId=ident,reportId=report['id'],basis=basis,
                issueIds=sorted(keys),answer=answer,selected=selected,waived=waived,methods=methods,
                chooseCandidates=choose_candidates,stage='script' if selected else None,
                commandId=f'{cid}:stress-repair:{ident}',planId=None,legacyChoiceId=legacy_choice))

    def _settle_stress_plan(self,cid,plan,state):
        """Commit settlement and clearing the resume pointer in one transaction."""
        with transaction(self.db_path) as db:
            run=row(db,'SELECT cursor FROM continuous_run WHERE id=?',cid);c=json.loads(run['cursor'])
            pending=c.get('pendingStressDecision') or {}
            belongs=pending.get('planId')==plan['id']
            for issue in (i for i in plan['issues'] if 'option' in i):
                key=issue['id'];entries=c.get('attempts',{}).get(key,[])
                matched=[v for v in entries if not v.get('settled') and (v.get('planId')==plan['id'] or belongs and v.get('decisionId')==pending.get('decisionId'))]
                # Legacy cursors predate decisionId/planId and may retain duplicate unsettled entries for the same method.
                method=issue.get('option',{}).get('proposal')
                legacy=[v for v in entries if not v.get('settled') and not v.get('planId') and v.get('result')=='待复核' and v.get('method')==method]
                for entry in matched or legacy:
                    entry.update(result=state,settled=True,planId=plan['id'])
                    c.setdefault('rounds',{})[key]=max(c.get('rounds',{}).get(key,0),entry['round'])
            if c.get('planId')==plan['id']:c['planId']=None
            if belongs:c['pendingStressDecision']=None
            db.execute('UPDATE continuous_run SET cursor=?,updated_at=? WHERE id=?',(dumps(c),self.clock(),cid))

    def _resume_stress_decision(self,cid,work):
        value=self._continuous_checkpoint(cid);c=value['cursor'];eid=value['episode_id']
        pending=c.get('pendingStressDecision')
        pid=(pending or {}).get('planId') or c.get('planId')
        if not pid and pending:
            with connect(self.db_path) as db:
                prior=self._existing_command(db,pending['commandId'],'start_repair_plan',
                    [eid,'report',pending['reportId'],pending['selected'],False,2])
            if prior:
                pid=prior['planId'];pending['planId']=pid
                self._continuous_cursor(cid,pendingStressDecision=pending)
        plan=next((p for p in work['plans'] if p['id']==pid),None)
        if not plan:plan=next((p for p in work['plans'] if p['state']=='open'),None)
        if not plan and not pending:
            # A pre-upgrade plan may have finished before its last attempt was settled.
            plan=next((p for p in work['plans'] if any('option' in i for i in p['issues']) and p['state'] in ('done','unresolved') and any(
                a.get('result')=='待复核' and (a.get('planId')==p['id'] or not a.get('planId') and a.get('method')==i.get('option',{}).get('proposal'))
                for i in p['issues'] for a in c.get('attempts',{}).get(i['id'],[]))),None)
        if plan:
            state=self._continuous_repair(cid,plan['id']) if plan['state']=='open' else plan['state']
            self._settle_stress_plan(cid,plan,state)
            return True
        if not pending:return False
        with connect(self.db_path) as db:
            current=adopted(db,eid);basis=upstream_basis(db,eid)
            own_candidate_progress=pending.get('candidateProgress') and all(
                pending['basis'].get(stage)==vid or db.execute('SELECT source_run_id FROM version WHERE id=?',(vid,)).fetchone()[0] in c['ownedRuns']
                for stage,vid in basis.items())
        if pending['reportId']!=current.get('stress') or pending['basis']!=basis and not own_candidate_progress:
            self._continuous_cursor(cid,pendingStressDecision=None)
            return True
        # Resolution and its log are one command; a crash cannot separate the two.
        with transaction(self.db_path) as db:
            def apply():
                if upstream_basis(db,eid)!=pending['basis'] or adopted(db,eid).get('stress')!=pending['reportId']:raise UserChange()
                live=json.loads(row(db,'SELECT cursor FROM continuous_run WHERE id=?',cid)['cursor'])
                for key,reason in pending['waived'].items():
                    self._resolve_stress(db,pending['reportId'],key,'expert_accepted',reason,'本版专家决定',pending['basis'])
                    db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',(new_id(),cid,eid,'stress','waive',key,reason,dumps(dict(versionId=pending['reportId'],decisionId=pending['decisionId'])),self.clock()))
                if pending['selected'] and not pending['chooseCandidates']:
                    for key,method in pending['methods'].items():
                        entries=live.setdefault('attempts',{}).setdefault(key,[])
                        existing=next((a for a in reversed(entries) if a.get('decisionId')==pending['decisionId'] or not a.get('decisionId') and a.get('result')=='待复核' and a.get('method')==method),None)
                        if existing:existing['decisionId']=pending['decisionId']
                        else:entries.append(dict(round=live.get('rounds',{}).get(key,0)+1,method=method,result='待复核',decisionId=pending['decisionId'],planId=None,settled=False))
                    if not pending.get('legacyChoiceId'):
                        db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',(new_id(),cid,eid,'stress','choose_option',pending['reportId'],'按专家方案返修',dumps(dict(choices=pending['answer'],decisionId=pending['decisionId'])),self.clock()))
                db.execute('UPDATE continuous_run SET cursor=?,updated_at=? WHERE id=?',(dumps(live),self.clock(),cid))
                return dict(ok=True)
            self._command(db,f'{cid}:stress-decision:'+pending['decisionId'],'stress_decision',
                          [pending['reportId'],pending['basis'],pending['answer'],pending['decisionId']],apply)
        if not pending['selected']:
            self._continuous_cursor(cid,pendingStressDecision=None)
            return True
        if pending['chooseCandidates']:
            # Keep the decision until candidate selection has durably handed off.
            report=self._continuous_art(eid,'stress')
            report=next(v for v in report['versions'] if v['id']==pending['reportId'])
            issues=[i for i in report['content']['issues'] if i['id'] in pending['selected']]
            self._stress_final_ruling(cid,'script',current['script'],report,issues,[])
            return True
        job=self.start_repair_plan(eid,'report',pending['commandId'],pending['reportId'],pending['selected'],max_rounds=2)
        pending['planId']=job['planId']
        self._continuous_cursor(cid,pendingStressDecision=pending,planId=job['planId'])
        return True



    def _continuous_discuss(self,cid,stage,goal,base=None,prompt_images=None):
        self._continuous_create(cid,stage,goal,base=base,readonly=True,prompt_images=prompt_images)
        rid=self._continuous_record(cid)['cursor']['runId']
        return json.loads((self.store.run_dir(rid)/'result.json').read_text())['reply']

    def _stress_final_ruling(self,cid,stage,vid,report,issues,findings):
        value=self._continuous_checkpoint(cid)
        eid=value['episode_id']
        with connect(self.db_path) as db:
            basis=upstream_basis(db,eid)
        relevant=issues
        with connect(self.db_path) as db:
            repaired=db.execute("SELECT r.manifest_relpath FROM run r JOIN repair_run rr ON rr.run_id=r.id "
                                "JOIN repair_plan p ON p.id=rr.plan_id WHERE p.report_version_id=? "
                                "ORDER BY r.rowid DESC",(report['id'],)).fetchall()
        scene_ids={s for i in issues for s in i.get('sceneIds',[])}
        for record in repaired:
            manifest,_=self.store.load_manifest(record[0])
            if set(manifest.get('repairStep',{}).get('keys',[])).intersection(i['id'] for i in issues):
                scene_ids.update(manifest.get('repairSceneIds',[]))
        doc=self._continuous_version(vid)
        current=dict(scenes=[s for s in doc.get('scenes',[]) if s['id'] in scene_ids],
                     shootingSegments=[s for s in doc.get('shootingSegments',[]) if s.get('sceneId') in scene_ids])
        material=dict(current=current,issues=relevant,findings=findings,
                      attempts=value['cursor'].get('attempts',{}))
        def validate(a):
            if isinstance(a,dict) and a.get('action') in ('adopt','revise') and isinstance(a.get('reason'),str) and a['reason'].strip():
                return []
            return ['请明确采用或返修并说明理由']
        answer,_=self._continuous_bounded_json(cid,'返修取舍',vid,
            '常规返修已完成。你决定本阶段的当前稿能否采用。独审意见和核对结论可驳回。'
            '采用当前稿或退回写稿人只改你确认的问题。reply {"action":"adopt 或 revise","reason":"采用理由或具体改法"}。',
            material,validate,stage='stress')
        self._continuous_checkpoint(cid)
        self._continuous_log(cid,'stress','expert_judgment',vid,answer['reason'],dict(decision=answer['action'],issues=[i['id'] for i in relevant]))
        if answer['action']=='revise':
            choices={i['id']:dict(proposal=answer['reason']) for i in issues}
            job=self.start_repair_plan(eid,'report',f'{cid}:final-local:{vid}:{fingerprint(choices)}',
                                       report['id'],choices,confirm_new_round=True)
            self._continuous_cursor(cid,planId=job['planId'],pendingStressDecision=None)
            return
        with transaction(self.db_path) as db:
            if basis!=upstream_basis(db,eid) or adopted(db,eid).get('stress')!=report['id']:
                raise UserChange()
            for issue in relevant:
                self._resolve_stress(db,report['id'],issue['id'],'expert_accepted',answer['reason'],'本版专家决定',basis)
            cursor=json.loads(row(db,'SELECT cursor FROM continuous_run WHERE id=?',cid)['cursor'])
            cursor['pendingStressDecision']=None
            db.execute('UPDATE continuous_run SET cursor=?,updated_at=? WHERE id=?',(dumps(cursor),self.clock(),cid))
