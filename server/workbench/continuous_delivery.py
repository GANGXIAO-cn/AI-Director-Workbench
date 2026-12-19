"""Continuous delivery verification, preview and explicit package acceptance."""
import json
from .db import connect,dumps,new_id
from .errors import Conflict, Rejected
from .productionnotes import same_handoff
from .workflow import needs_manuscript_review
from . import deliverybindings
from .planwriting import revision_plan_segments


def plan_repair_segments(plan, problem):
    segments = problem.get('affectedSegments') or ([problem['segment']] if problem.get('segment') else [])
    if segments:
        if not set(segments) <= {s['id'] for s in plan['segments']}:
            raise Conflict('受影响段已变化，重新读取采用分镜')
        return list(dict.fromkeys(segments))
    if problem.get('shotIds'):
        by_shot = {s['id']: s['segment'] for s in plan['shots']}
        if not set(problem['shotIds']) <= by_shot.keys():
            raise Conflict('受影响镜头已变化，重新读取采用分镜')
        return list(dict.fromkeys(by_shot[sid] for sid in problem['shotIds']))
    return revision_plan_segments(plan, problem['problem']) or None


class ContinuousDelivery:
    def _continuous_settle_report_impacts(self,cid):
        eid=self._continuous_record(cid)['episode_id']
        from .stressrepairs import upstream_basis,adopted
        from .db import transaction
        retired=[]
        with transaction(self.db_path) as db:
            report=adopted(db,eid).get('stress')
            if report:
                settled=self._settle_verified_report_impacts(db,report,upstream_basis(db,eid))
                if settled:
                    owned=set(self._continuous_record(cid)['cursor'].get('ownedRuns',[]))
                    retired=[r['id'] for r in db.execute("SELECT v.id,v.source_run_id FROM version v JOIN run r ON r.id=v.source_run_id JOIN task t ON t.id=r.task_id WHERE v.base_id=? AND t.goal LIKE '根据核对结果修订受影响内容：%'",(report,)) if r['source_run_id'] in owned]
        if retired:
            cursor=self._continuous_record(cid)['cursor']
            self._continuous_cursor(cid,ignoredVersions=list(dict.fromkeys([*cursor.get('ignoredVersions',[]),*retired])))
        with connect(self.db_path) as db:
            impacts=[dict(r) for r in db.execute("SELECT * FROM impact WHERE episode_id=? AND state='pending' AND kind='workflow_change' AND source_ref LIKE 'stress:%'",(eid,))]
            settled=[]
            for impact in impacts:
                version=db.execute('SELECT content,base_id FROM version WHERE id=?',(impact['source_ref'].split(':',1)[1],)).fetchone()
                base=db.execute('SELECT content FROM version WHERE id=?',(version['base_id'],)).fetchone() if version else None
                if not base:continue
                old,new=json.loads(base[0]),json.loads(version['content'])
                if same_handoff(old,new):settled.append(impact)
        for impact in settled:
            self.resolve_impact(impact['id'],f'{cid}:report-text-only:{impact["id"]}')
            self._continuous_log(cid,'delivery','choose_option',impact['id'],'审查报告仅更新诊断文字，制作交接未变，沿用已有成果',{})
        if settled:
            stages={i['target_ref'].removeprefix('workflow:') for i in settled}
            cursor=self._continuous_record(cid)['cursor'];obsolete=[]
            with connect(self.db_path) as db:
                for rid in cursor.get('queue',[]):
                    task=db.execute('SELECT t.stage,t.goal,r.status FROM run r JOIN task t ON t.id=r.task_id WHERE r.id=?',(rid,)).fetchone()
                    if task and task['stage'] in stages and task['status']!='running' and task['goal'].startswith('根据核对结果修订受影响内容：'):obsolete.append(rid)
            if obsolete:self._continuous_cursor(cid,queue=[rid for rid in cursor.get('queue',[]) if rid not in obsolete],runId=None)

    def _continuous_delivery_problem(self,cid,problem):
        value=self._continuous_record(cid);eid=value['episode_id'];stage=problem['stage'];reason=problem['problem']
        if problem.get('localImpact'):
            from .continuous import PROGRESS,production_position
            from . import localrevision
            pos=production_position(value['cursor'])
            if pos<0:
                pos=max((PROGRESS.index(k) for k,v in value['cursor'].get('base',{}).items() if v and k in PROGRESS),default=-1)
            if stage in PROGRESS and pos==PROGRESS.index(stage):
                return localrevision.recheck_impact(self,cid,problem['localImpact'])
        if problem.get('localImpact') or problem.get('impactId'):
            from . import deliveryrepair
            return deliveryrepair.recheck(self,cid,problem)
        if problem.get('kind') in deliverybindings.KINDS:
            deliverybindings.repair(self, cid, eid, problem)
            return True
        if problem.get('kind') == 'required_reference':
            from . import imagechoices
            from .db import transaction
            with transaction(self.db_path) as db:
                from .stressrepairs import adopted
                versions=adopted(db,eid)
                rules=imagechoices.requirements(db,eid)
                rule=next((r for r in rules if r['versionId']==problem['versionId']),None)
                if rule and problem.get('affectedSegments'):
                    db.executemany('INSERT OR REPLACE INTO delivery_reference VALUES(?,?,?,?,?,?)', [
                        (eid,versions['plan'],versions['prompts'],sid,rule['versionId'],dumps(rule))
                        for sid in problem['affectedSegments']])
                    return True
        if problem.get('kind') in ('total_duration','segment_duration') or (stage=='prompts' and problem.get('segment')):
            from . import deliveryrepair
            if deliveryrepair.repair(self,cid,problem):
                return True
        if stage=='space':
            pending=self._continuous_confirm_supplements(cid,'delivery')
            if pending:
                from .continuous import Halt
                self._continuous_update(cid,state='failed',reason='交付保留待确认的制作补充：'+'；'.join(pending),choice=None)
                raise Halt()
            return True
        if stage=='cast' and problem.get('segment'):
            self._continuous_cast(cid,{problem['segment']})
            return True
        # File contents are immutable. Recover the exact bytes from an earlier
        # verified delivery, never regenerate a different image for this reference.
        if stage=='assets' and problem.get('file') and problem.get('segment'):
            art=self._continuous_art(eid,'prompts')
            doc=self._continuous_version(art['adopted_version_id'])
            refs=doc.get('segments',{}).get(problem['segment'],{}).get('refs',[])
            ref=next((r for r in refs if r['label']==problem['file']),None)
            if ref and self._restore_delivery_asset(eid,ref['assetVersionId']):
                return True
        self._continuous_problem(cid,reason,stage='delivery')

    def _restore_delivery_asset(self,eid,vid):
        from .storage import sha256_bytes,write_atomic
        digest=self.asset_version(vid)['sha256']
        with connect(self.db_path) as db:
            packages=list(db.execute('SELECT relpath,manifest_hash FROM delivery WHERE episode_id=? ORDER BY created_at DESC',(eid,)))
        from .storage import canonical
        for prior in packages:
            root=self.store.root/prior['relpath']
            try:
                manifest=json.loads((root/'manifest.json').read_text())
                if sha256_bytes(canonical(manifest)) != prior['manifest_hash']:
                    continue
                for name, expected in manifest['files'].items():
                    if expected!=digest:continue
                    data=(root/name).read_bytes()
                    if sha256_bytes(data)==digest:
                        write_atomic(self.store.blob_path(digest),data)
                        return True
            except (OSError,ValueError,KeyError):
                continue
        return False

    def _continuous_prepare_handoff(self,cid):
        value=self._continuous_checkpoint(cid);eid=value['episode_id']
        self._continuous_cursor(cid,stage='delivery',phase='verify')
        self._continuous_settle_report_impacts(cid)
        while True:
            problems,_=self.delivery_problems(eid,'full')
            if not problems:
                # Old records without an affected object can be retired once
                # current files, timings, references and scope have passed.
                from .delivery import version_notice
                from .db import transaction
                with transaction(self.db_path) as db:
                    rows=db.execute("SELECT * FROM impact WHERE episode_id=? AND kind='workflow_change' AND state='pending'",(eid,))
                    db.executemany("UPDATE impact SET state='resolved' WHERE id=?",[(r['id'],) for r in rows if version_notice(r)])
                break
            problem=problems[0];cursor=self._continuous_record(cid)['cursor']
            key=dumps({k:problem.get(k) for k in ('stage','kind','segment','file','impactId','localImpact','versionId','cell','shotIds','problem') if k!='impactId' or problem.get('impactId') is not None});attempts=cursor.get('deliveryAttempts',{})
            if attempts.get(key,0)>=2:
                segments=problem.get('affectedSegments') or ([problem['segment']] if problem.get('segment') else None)
                plan_id=cursor.get('base',{}).get('plan')
                if problem['stage']=='plan' and plan_id:
                    segments=plan_repair_segments(self._continuous_version(plan_id), problem)
                self._continuous_problem(cid,problem['problem'],stage='delivery',segments=segments)
            attempts[key]=attempts.get(key,0)+1
            self._continuous_cursor(cid,deliveryAttempts=attempts,stage='delivery',phase='repair')
            if not self._continuous_delivery_problem(cid,problem):return False
            self._continuous_checkpoint(cid)
        return True

    def _continuous_delivery(self,cid):
        value=self._continuous_checkpoint(cid)
        eid=value['episode_id']
        self._continuous_cursor(cid,stage='delivery',phase='verify')
        cursor=value['cursor']
        if cursor.get('roleProtocol'):
            with connect(self.db_path) as db:
                receipts=self._role_receipts(db,eid)
                missing=[]
                for rec in receipts:
                    owned=db.execute("SELECT 1 FROM adoption a JOIN ai_decision d ON d.ref=a.id AND d.kind='adopt' WHERE d.continuous_id=? AND a.version_id=?",(cid,rec['version'])).fetchone()
                    if not owned or rec.get('effectiveRelease'):continue
                    stage=rec['stage']
                    review_needed=needs_manuscript_review(stage,skips_diagnosis=not any(r['stage']=='stress' for r in receipts))
                    missing_review=review_needed and not (rec['review'] or rec.get('revisionAcceptance'))
                    if (stage!='prompts' and not rec['ruling']) or missing_review:
                        missing.append((stage,rec['version'],missing_review))
            if missing:
                names='、'.join(stage for stage,_,_ in missing)
                self._continuous_problem(cid,'交付依据缺少审核或采用回执：'+names,stage='delivery')
        result=self.deliver(eid,'full',f'{cid}:deliver:{cursor.get("deliveryRound",0)}')
        delivery=self.delivery_view(result['deliveryId'])
        # A resumed episode may already have its adopted publication copy from an older workbench.
        from .filmauto import resume_delivery
        start = resume_delivery(self, delivery['id'])
        self._continuous_cursor(cid,stage='delivery',phase='done',deliveryId=delivery['id'])
        state = start.get('state')
        progress = {
            '不生成视频': '不生成视频，可在第 11 步下载图文包',
            '历史交付': '本包为历史交付，未再次启动影音制作',
            '已结束': '本次影音制作已结束',
            '待开工': '影音制作待开工',
            '已开工': '影音制作已开工',
            '开工受阻': '影音制作开工受阻',
            '等待自动重试': '影音制作等待自动重试',
        }.get(state, '影音制作状态尚未核实')
        if state in ('开工受阻', '等待自动重试') and start.get('error'):
            progress += '，' + start['error']
        reason = '交付核验已完成 · ' + progress
        self._continuous_update(cid,state='done',reason=reason,choice=None)
        return True

    def _publication_prompt_changes(self,eid,vid):
        with connect(self.db_path) as db:
            frozen=db.execute('SELECT basis FROM version_publish_basis WHERE version_id=?',(vid,)).fetchone()
            current=self._publish_basis(db,eid)
        prior=json.loads(frozen[0]) if frozen else {}
        old_id=prior.get('versions',{}).get('prompts')
        new_id=current['versions'].get('prompts')
        if not old_id or not new_id:return None
        before=self._continuous_version(old_id);after=self._continuous_version(new_id)
        changed={}
        for sid in sorted(before['segments'].keys() | after['segments'].keys()):
            old=before['segments'].get(sid,{});new=after['segments'].get(sid,{})
            fields={key:dict(before=old.get(key),after=new.get(key)) for key in sorted(old.keys() | new.keys())
                    if old.get(key)!=new.get(key)}
            if fields:changed[sid]=fields
        other={key:dict(before=before.get(key),after=after.get(key)) for key in sorted(before.keys() | after.keys())
               if key!='segments' and before.get(key)!=after.get(key)}
        return dict(promptVersion=new_id,changedSegments=changed,otherChanges=other,
                    currentSynopsis=current['synopsis'],musicBasisChanged=prior.get('segments')!=current['segments'])
