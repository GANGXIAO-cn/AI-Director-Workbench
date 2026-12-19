"""Continuous acting, shot planning, observations and segment reviews."""
import json
from .worksheet import asset_product_code
from .db import connect,transaction,dumps,new_id
from .errors import Rejected,row
from . import timeline,shotrefs,productionnotes


from .continuous_judgments import ContinuousJudgments, compact_shots, fingerprint


from .promptrepairs import PromptRepairs


class ContinuousFinishing(ContinuousJudgments, PromptRepairs):
    def _continuous_internal_version(self,cid,vid):
        cursor=self._continuous_record(cid)['cursor']
        cursor['ownedVersions']=list(dict.fromkeys([*cursor.get('ownedVersions',[]),vid]))
        # Internal version writes use existing public editing commands. Reconcile
        # their notification without swallowing a concurrent user's real draft.
        with connect(self.db_path) as db:
            eid=self._continuous_record(cid)['episode_id']
            actual=[r['id'] for r in db.execute('SELECT v.id,v.source_run_id FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE a.episode_id=? ORDER BY v.created_at,v.rowid',(eid,)) if r['source_run_id'] not in cursor['ownedRuns'] and r['id'] not in cursor['ownedVersions']]
        if actual==cursor.get('userStamp',actual):cursor['pendingUserChange']=False
        self._continuous_update(cid,cursor=cursor)
        return vid

    def _continuous_json(self,cid,stage,instruction,validate,base=None,prompt_images=None):
        eid=self._continuous_record(cid)['episode_id']
        base=base or self._continuous_art(eid,stage)['adopted_version_id']
        context=dict(base=base,prompt_images=(False if prompt_images is None else prompt_images) if stage=='prompts' else None)
        def check(answer):
            result=validate(answer)
            return ([] if result else ['未通过结构或引用校验']) if isinstance(result,bool) else result
        answer,_=self._continuous_bounded_json(cid,'阶段只读判断',fingerprint([stage,instruction,context]),
            instruction,context,check,stage=stage,legacy=context)
        return answer

    def _continuous_cast(self,cid,segments=None):
        eid=self._continuous_record(cid)['episode_id'];art=self._continuous_art(eid,'plan')
        plan=next(v['content'] for v in art['versions'] if v['id']==art['adopted_version_id'])
        matrix=self.cast_matrix(eid)
        missing_items=[]
        missing_segments=[]
        for segment in matrix['rows']:
            sid=segment['segment']
            if segments is not None and sid not in segments:continue
            shots=[s for s in plan['shots'] if s['segment']==sid]
            visible={role for shot in shots for role in shot.get('visibleRoles',[])}
            for role in matrix['roles']:
                cell=segment['cells'].get(role,{})
                if cell.get('status') in ('ok','absent'):continue
                vid=cell.get('assetVersionId');note='按采用方案的 visibleRoles 确认出镜'
                present=role in visible
                vid=vid or matrix['roster'][role].get('assetVersionId')
                if present and not vid:
                    missing_items.append(f'{sid} · {role}')
                    if sid not in missing_segments:
                        missing_segments.append(sid)
                    continue
                self.set_cast(eid,sid,role,'ok' if present else 'absent',vid if present else None,note=note,command_id=f'{cid}:cast:{art["adopted_version_id"]}:{sid}:{role}:{vid}:{present}')
                self._continuous_log(cid,'plan','fill_observation',sid+':'+role,note,dict(status='ok' if present else 'absent',assetVersionId=vid if present else None))
        if missing_items:
            summary = (
                missing_items[0] + ' 在镜头中出场，但尚无采用的身份图'
                if len(missing_items) == 1
                else '以下段与角色在镜头中出场，但尚无采用的身份图（请一轮合并处理）：' + '；'.join(missing_items)
            )
            self._continuous_problem(cid, summary, stage='plan', segments=missing_segments)

    def _continuous_shot_observations(self,cid,vid,segments=None):
        # Compatibility entry point for existing repair callers. Observations
        # remain historical evidence, never a prompt assembly prerequisite.
        return vid

    def _continuous_version(self,vid):
        with connect(self.db_path) as db:return json.loads(row(db,'SELECT content FROM version WHERE id=?',vid)['content'])

    def _continuous_products(self,cid, *, adopted_handoff=False):
        eid=self._continuous_record(cid)['episode_id']
        placement_state=self.product_placements(eid,check_prompt_refs=False,sync_adopted=adopted_handoff)
        if not placement_state['minimum']:return
        plan_art=self._continuous_art(eid,'plan');plan_id=plan_art['adopted_version_id']
        plan=self._continuous_version(plan_id);shots=compact_shots(plan)
        cursor=self._continuous_record(cid)['cursor']
        with connect(self.db_path) as db:
            drawing_allowed=set(self._kickoff(db,eid)['spec'].get('productDrawingReferences',[]))
            from . import referenceops
            reference_decisions,stale_references=referenceops.decisions(db,eid,plan)
            product_ids=dict(db.execute('SELECT code,version_id FROM episode_product WHERE episode_id=?',(eid,)))
        pending=cursor.get('pendingProductBindings') or {}
        if pending.get('planId')!=plan_id or any(r.get('basisHash')==pending.get('basis') and
                r.get('decisionSource')=='local_fallback' for r in cursor.get('judgmentReceipts',{}).values()):
            pending={}
        grid_ids={s['id'] for s in plan['segments'] if s['strategy']=='grid'}
        outdated=any(r.get('drawingReference') and (r['code'] not in drawing_allowed or r['segment'] not in grid_ids)
                     for r in placement_state['records'])
        if not pending and not outdated and placement_state['verified']>=placement_state['minimum']:
            scopes={}
            for r in placement_state['records']:
                if not r['issue']:scopes.setdefault((r['code'],r['scene_version']),[]).append(r['shot_id'])
            for (code,vid),shot_ids in scopes.items():
                rule=self._continuous_image_rule(eid,vid)
                if not set(shot_ids)<=set((rule or {}).get('shotIds',[])):
                    self._continuous_bind(cid,vid,shot_ids,plan_id,'product:'+code,fingerprint([plan_id,code,vid,shot_ids]),'沿用已登记商品镜头',rule)
            direct={r['segment'] for r in placement_state['records'] if not r['issue'] and r['directReference']}
            if any(s['strategy']=='grid' and s['id'] in direct for s in plan['segments']):
                self._product_flex(cid,plan_art,plan_id,plan,direct)
            return
        byshot_plan = {s['id']: s for s in shots}
        stale_records = [
            r for r in placement_state['records']
            if r.get('issue') == '关联镜头已变动，须复核入景位置'
            and r['shot_id'] in byshot_plan
            and referenceops.permitted(reference_decisions, product_ids.get(r['code']), [r['shot_id']])
        ]
        if not pending and not outdated and stale_records and (placement_state['verified'] + len(stale_records) >= placement_state['minimum']):
            stale_ids = {r['shot_id'] for r in stale_records}
            stale_shots = [
                dict(id=s['id'], segment=s['segment'], scene=(s.get('origin') or {}).get('scene'),
                     action=s.get('action', ''), visibleRoles=s.get('visibleRoles', []), propStates=s.get('propStates', {}))
                for s in shots if s['id'] in stale_ids
            ]
            stale_pairs = {(r['code'], r['shot_id']) for r in stale_records}
            stale_materials = dict(
                stalePlacements=[
                    dict(code=r['code'], name=(r.get('product') or {}).get('name', r['code']),
                         shotId=r['shot_id'], previousIntent=r.get('intent', ''))
                    for r in stale_records
                ],
                shots=stale_shots,
            )
            def valid_stale(a):
                entries = a.get('placements') if isinstance(a, dict) else None
                if not isinstance(entries, list) or len(entries) != len(stale_pairs):
                    return ['须逐条回复全部待复核的商品镜头']
                seen = set()
                for v in entries:
                    if not isinstance(v, dict) or (v.get('code'), v.get('shotId')) not in stale_pairs:
                        return ['仅复核指定的待复核商品与镜号']
                    if not isinstance(v.get('keep'), bool):
                        return ['keep 须为布尔值']
                    if v['keep'] and (not isinstance(v.get('intent'), str) or not v['intent'].strip()):
                        return ['保留该镜落点时须填写摆放或使用安排 intent']
                    seen.add((v['code'], v['shotId']))
                return [] if seen == stale_pairs else ['待复核商品镜头不完整']
            check_ans, check_basis = self._continuous_bounded_json(
                cid, '商品镜头复核', plan_id,
                '仅复核已变动镜头的商品落点是否仍成立。若该镜仍可自然承载该商品，keep 填 true 并更新 intent；若该镜已不再适合，keep 填 false。'
                'reply {"placements":[{"code":"目录编号","shotId":"镜号","keep":true,"intent":"摆放或使用安排"}]}。',
                stale_materials, valid_stale,
            )
            if all(v['keep'] for v in check_ans['placements']):
                by_pair = {(r['code'], r['shot_id']): r for r in stale_records}
                refreshed_scopes = {}
                for v in check_ans['placements']:
                    rec = by_pair[(v['code'], v['shotId'])]
                    master_vid = self.use_project_product(eid, v['code'], f"{cid}:product-ref:{v['code']}")['versionId']
                    keep_vid = rec.get('scene_version') or master_vid
                    keep_obs = (rec.get('observation') or '') if keep_vid != master_vid else ''
                    self.save_product_placement(
                        eid, v['code'], v['shotId'], v['intent'], keep_vid, keep_obs,
                        f"{cid}:product-placement:{plan_id}:{v['code']}:{v['shotId']}:{check_basis}",
                    )
                    refreshed_scopes.setdefault((v['code'], keep_vid), []).append(v['shotId'])
                for r in placement_state['records']:
                    if not r['issue']:
                        refreshed_scopes.setdefault((r['code'], r['scene_version']), []).append(r['shot_id'])
                for (code, vid), shot_ids in refreshed_scopes.items():
                    deduped = list(dict.fromkeys(shot_ids))
                    rule = self._continuous_image_rule(eid, vid)
                    if not set(deduped) <= set((rule or {}).get('shotIds', [])):
                        self._continuous_bind(cid, vid, deduped, plan_id, 'product:' + code, check_basis, '沿用已登记商品镜头', rule)
                direct = {
                    byshot_plan[sid]['segment']
                    for (code, vid), sids in refreshed_scopes.items()
                    if vid == product_ids.get(code)
                    for sid in sids if sid in byshot_plan
                }
                if any(s['strategy'] == 'grid' and s['id'] in direct for s in plan['segments']):
                    self._product_flex(cid, plan_art, plan_id, plan, direct)
                return
        with connect(self.db_path) as db:
            pid=self._episode_in(db,eid)['project_id']
            products=[dict(r) for r in db.execute('SELECT code,version_id,source FROM episode_product WHERE episode_id=? ORDER BY code',(eid,))]
        catalog=[json.loads(r['source']) for r in products] or self.project_resources(pid,eid)['products']
        if not catalog:raise Rejected('项目商品目录缺少可使用的商品主图')
        bycode={r['code']:r for r in catalog}
        ids={s['id'] for s in shots}
        slim_shots=[dict(id=s['id'],segment=s['segment'],scene=(s.get('origin') or {}).get('scene'),action=s.get('action',''),visibleRoles=s.get('visibleRoles',[]),propStates=s.get('propStates',{})) for s in shots]
        materials=dict(products=[dict(code=r['code'],name=r['name']) for r in catalog],shots=slim_shots,minimum=placement_state['minimum'],
                       referenceDecisions=reference_decisions,staleReferenceDecisions=stale_references)
        pinned={(code,shot['id']) for code,product in bycode.items() for shot in shots
                if (product['name'] in dumps(shot) or any(r['code']==code and r['shot_id']==shot['id'] for r in placement_state['records']))
                and referenceops.permitted(reference_decisions,product_ids.get(code),[shot['id']])}
        def valid(a):
            entries=a.get('placements') if isinstance(a,dict) else None
            if not isinstance(entries,list) or not all(isinstance(v,dict) and v.get('code') in bycode and v.get('shotId') in ids and isinstance(v.get('intent'),str) and v['intent'].strip() for v in entries):return ['须引用实际商品和镜头并说明用途']
            actual={(v['code'],v['shotId']) for v in entries}
            if any(not referenceops.permitted(reference_decisions,product_ids.get(v['code']),[v['shotId']]) for v in entries):
                return ['此镜用途已由专家解除，请选择符合现有决定的落点']
            if not pinned<=actual:return ['保留分镜指定的商品镜头']
            return [] if len(actual)>=materials['minimum'] else ['须覆盖规定数量的商品落点']
        if pending:
            answer,basis=pending['answer'],pending['basis']
        else:answer,basis=self._continuous_bounded_json(cid,'商品镜头安排',plan_id,
            '若分镜已有商品镜头，沿用其位置；否则选自然落点。商品主图独立随段输入，空景无需显示商品。reply {"placements":[{"code":"目录编号","shotId":"已有镜号","intent":"摆放或使用安排"}]}。',materials,valid)
        byshot={s['id']:s for s in shots}
        segments={byshot[v['shotId']]['segment'] for v in answer['placements'] if v['code'] not in drawing_allowed}
        grid_ids={s['id'] for s in plan['segments'] if s['strategy']=='grid'}-segments
        drawings={}

        if any(s['id'] in segments and s['strategy']=='grid' for s in plan['segments']):
            plan_id=self._product_flex(cid,plan_art,plan_id,plan,segments)
        self._continuous_cursor(cid,pendingProductBindings=dict(planId=plan_id,answer=answer,basis=basis))
        scopes={}
        for v in answer['placements']:
            code=v['code'];sid=v['shotId']
            vid=self.use_project_product(eid,code,f'{cid}:product-ref:{code}')['versionId']
            target=byshot[sid]['segment']
            if target in grid_ids:
                drawings.setdefault(target,[]).append(dict(code=code,shotId=sid,intent=v['intent'],master=vid))
                continue
            self.save_product_placement(eid,code,sid,v['intent'],vid,'',f'{cid}:product-placement:{plan_id}:{code}:{sid}:{basis}')
            scopes.setdefault((code,vid),[]).append(sid)
        for (code,vid),shot_ids in scopes.items():
            self._continuous_bind(cid,vid,list(dict.fromkeys(shot_ids)),plan_id,'product:'+code,basis,'视频段携带独立商品主图',self._continuous_image_rule(eid,vid))

        self._continuous_cursor(cid,pendingProductBindings=None,productDrawings=drawings)

    def _product_flex(self,cid,art,plan_id,plan,segments):
        updated=[dict(s,strategy='flex') if s['id'] in segments else s for s in plan['segments']]
        result=self.save_manual(art['id'],plan_id,dict(segments=updated),f'{cid}:product-flex:{plan_id}:'+fingerprint(updated),note='商品主图独立随段输入')
        vid=self._continuous_internal_version(cid,result['versionId'])
        from .workflow import binding_candidate
        working=binding_candidate.get()
        if working and working['episode']==art['episode_id']:
            working['version']=vid
        else:
            self._continuous_adopt(cid,'plan',vid)
        return vid

    def _continuous_prompt_revision(self,cid,vid,affected,instruction,*,notes_only=False,sync_layout=False):
        eid=self._continuous_record(cid)['episode_id'];old=self._continuous_version(vid)
        plan=self._continuous_version(self._continuous_art(eid,'plan')['adopted_version_id'])
        affected=set(affected)
        from . import generationids
        from .videogroups import read
        with connect(self.db_path) as db:
            plan = read(db,eid,plan)
            frozen = generationids.for_version(self,db,vid)
        if (not sync_layout and (generationids.index(frozen) or generationids.index(plan))
                and frozen.get("generationMap")!=plan.get("generationMap")):
            raise Rejected("本版分组与当前分镜不符，未派发提示词返修")
        current_ids={s['id'] for s in plan['segments']}
        source_to_group=generationids.source_index(plan)
        affected={source_to_group.get(sid,sid) for sid in affected}
        resegmented=set(old['segments'])!=current_ids
        affected.intersection_update(current_ids)
        if affected:
            job=self._continuous_create(cid,'prompts',instruction+'。只返回当前请求指定段的完整内容。保留未变化窗口文字。',base=vid,prompt_images=True,prompt_segments=sorted(affected),prompt_notes_only=notes_only)
            revised=self._written_candidate(job)
            new=next(v for v in self._continuous_art(eid,'prompts')['versions'] if v['id']==revised)
        elif notes_only:
            job=self._continuous_create(cid,'prompts',instruction,base=vid,prompt_images=False,prompt_notes_only=True)
            return self._set_prompt_candidate(cid,self._written_candidate(job))
        elif sync_layout and resegmented:
            new=next(v for v in self._continuous_art(eid,'prompts')['versions'] if v['id']==vid)
        else:
            return vid
        content=new['content']
        assigned = plan
        plan=self._continuous_version(self._continuous_art(eid,'plan')['adopted_version_id'])
        with connect(self.db_path) as db:
            plan=read(db,eid,plan)
        if assigned.get("generationMap")!=plan.get("generationMap"):
            raise Rejected("返修期间分组已变，未合并或采用其他分组的稿件")
        current_ids={s['id'] for s in plan['segments']}
        # Preserve exact content, references and observation receipts outside the
        # affected scope, even when the model reformats its complete reply.
        merged={sid:entry for sid,entry in content['segments'].items() if sid in current_ids}
        for sid,entry in old['segments'].items():
            if sid not in affected and sid in current_ids:merged[sid]=entry
        if set(merged)!=current_ids:self._continuous_problem(cid,'分段修订未覆盖当前方案全部段号')
        preserved=dict(old,segments=merged)
        if 'notes' in content:preserved['notes']=content['notes']
        if 'supplements' in content:preserved['supplements']=content['supplements']
        if 'decisionNotes' in content:
            from .decisions import revised_segment_notes
            preserved['decisionNotes']=revised_segment_notes(old.get('decisionNotes',[]),content['decisionNotes'],affected,current_ids)
        if resegmented or preserved!=content:
            content=preserved
            with transaction(self.db_path) as db:
                result=self._new_version(db,new['artifact_id'] if 'artifact_id' in new else self._continuous_art(eid,'prompts')['id'],new['id'],'manual',content,baseline_from=new['id'],same_edition=True)
            result=self._continuous_internal_version(cid,result)
        else:result=new['id']
        from . import promptbasis
        with transaction(self.db_path) as db:
            promptbasis.record(db,result,vid,self._continuous_version(result),plan,scope=affected)
        self._set_prompt_candidate(cid,result)
        result=self._continuous_prepare_supplements(cid,'prompts',result)
        self._set_prompt_candidate(cid,result)
        return self._set_prompt_candidate(cid,self._continuous_shot_observations(cid,result,affected))

    def _continuous_structure(self,cid,vid,segment,issues):
        return self._continuous_prompt_revision(
            cid, vid, {segment}, '按已采用分镜在本段提示词内理顺动作、时长与衔接，只改本段：' + dumps(issues))

    def _prompt_problem_segments(self,cid,vid,reason):
        import re
        # A display lookup lists alternatives. None of them is a reported writing fault.
        reason = "；".join(part for part in reason.split("；") if not re.fullmatch(
            r"本版没有生成段 seg-\d+，可选 seg-\d+(?:、seg-\d+)*|本版没有原拍摄段 seg-\d+",part.strip()))
        if not reason:
            return set()
        # A parser diagnostic can mention the batch that produced the reply. That
        # identifies the original request, not a content defect in those shots.
        parser_error = (r"回复不是可解析的\s*JSON|JSONDecodeError|JSON\s*(?:格式|解析)(?:有误|错误|失败)|回包两次不符合契约|字段格式错误"
                        r"|(?:^|[：:\s])(?:Expecting (?:value|property name|[',:\s]+delimiter)|Unterminated string)(?:$|[：:,，\s])")
        if re.search(parser_error, reason, re.IGNORECASE):
            return set()
        if (
            '商品入景覆盖不足' in reason
            and '采用提示词的对应段未引用该商品参考' not in reason
            and '提示词未引用已登记商品参考' not in reason
        ):
            return set()
        eid=self._continuous_record(cid)['episode_id']
        from . import generationids
        from .videogroups import read
        with connect(self.db_path) as db:
            frozen=generationids.for_version(self,db,vid)
            if generationids.index(frozen):
                slots=frozen.get("segments") or frozen["layout"]["segments"]
                plan=dict(frozen,segments=slots)
            else:
                plan=read(db,eid,self._adopted_content(db,eid,'plan'))
                if generationids.index(plan):
                    # No verified association with this grouped cut. Do not guess a target.
                    return set()
        ids={s['id'] for s in plan['segments']}
        from .planwriting import revision_locations
        targets, excluded, _ = revision_locations(plan, reason)
        affected = set(targets)
        if affected:return affected
        ids -= excluded
        if not ids:return set()
        # A location-free diagnostic is a request to locate the fault, never an all-segment edit.
        from .segmentwriting import scope_outline
        material=dict(problem=reason, segments={k:v for k,v in scope_outline(plan).items() if k in ids})
        def validate(answer):
            items=answer.get('segments') if isinstance(answer,dict) else None
            return [] if isinstance(items,list) and all(isinstance(s,str) and s in ids for s in items) else ['请给出现有受影响段号']
        answer,_=self._continuous_bounded_json(cid,'定位提示词问题',vid,'仅定位有具体内容依据的问题段。无法归属、系统或回包问题返回空数组，不猜段号、不重审。reply {"segments":["受影响段号"]}。',material,validate,stage='prompts')
        return set(answer['segments'])

    def _verify_prompt_product_placements(self, cid, eid, candidate):
        placements = self.product_placements(eid, candidate=candidate, sync_adopted=True)
        failing = [r for r in placements['records'] if r.get('issue')]
        missing_ref = [r for r in failing
                       if r['issue'] == '采用提示词的对应段未引用该商品参考' and r.get('segment')]
        if not missing_ref and placements['verified'] >= placements['minimum']:
            return None, []
        missing_segments = sorted({r['segment'] for r in missing_ref})
        parts = []
        for r in failing:
            if r.get('issue') == '采用提示词的对应段未引用该商品参考' and r.get('segment'):
                parts.append(f"{r['segment']}/{r['shot_id']}（商品 {r['code']}）：{r['issue']}")
            else:
                parts.append(f"镜号 {r['shot_id']}（商品 {r['code']}）：{r['issue']}")
        details = '；'.join(parts) if parts else '尚未登记满足最低数量的商品落点'
        return details, missing_segments

    def _continuous_prompt_checks(self,cid,vid):
        """Writing includes the content check; fix concrete assembly errors locally.

        This is not another review/model judgment pass. Historical review methods
        remain available for reading old records, but active execution never calls them.
        """
        errors=self.adoption_gate(vid)['formatErrors']
        if errors:
            affected=self._prompt_problem_segments(cid,vid,'；'.join(errors))
            if affected:
                vid=self._continuous_prompt_revision(cid,vid,affected,'修正本次提示词的具体格式或引用错误：'+'；'.join(errors))
        return vid

    def _continuous_finish_stages(self,cid):
        eid=self._continuous_record(cid)['episode_id']
        from .continuous import production_position, PROGRESS
        cursor=self._continuous_record(cid)['cursor']
        if production_position(cursor) < PROGRESS.index('plan') and not (self._continuous_art(eid,'plan') or {}).get('adopted_version_id'):
            self._episode_image_review(cid,eid,self.asset_worksheet(eid)['rows'])
        plan_art=self._continuous_art(eid,'plan')
        accepted=plan_art and plan_art['adopted_version_id'] and self.adoption_gate(plan_art['adopted_version_id']).get('revisionAcceptance')
        if production_position(cursor)<PROGRESS.index('prompts') and not accepted:
            for stage in ('plan',):
                art=self._continuous_art(eid,stage)
                with connect(self.db_path) as db:
                    skipped=db.execute('SELECT reason FROM optional_stage_choice WHERE episode_id=? AND stage=?',(eid,stage)).fetchone()
                if skipped and skipped[0]:continue
                if not art or not art['adopted_version_id']:
                    self._continuous_stage(cid,stage)
            self._continuous_cast(cid)
            prompt_art=self._continuous_art(eid,'prompts')
            if prompt_art and prompt_art['adopted_version_id']:
                from . import promptbindings
                promptbindings.repair_known_targets(self,cid,eid,self._continuous_art(eid,'plan')['adopted_version_id'])
            self._continuous_required_bindings(cid)
            self._continuous_empty_scene_bindings(cid)
            self._continuous_products(cid, adopted_handoff=True)
            cursor=self._continuous_record(cid)['cursor'];art=self._continuous_art(eid,'prompts')
            receipt=cursor.get('finishingReceipt')
            if receipt and art and receipt==dict(worksheetRefs=1,plan=self._continuous_art(eid,'plan')['adopted_version_id'],prompts=art['adopted_version_id']):
                if (not self.adoption_gate(art['adopted_version_id'])['formatErrors']
                        and not self._continuous_reference_gaps(eid,self._continuous_version(art['adopted_version_id']),cid=cid)
                        and not self.adoption_gate(receipt['plan']).get('bindingPending')):return True
            # Last whole-content review belongs to 08, after actual reference bindings.
            plan_art=self._continuous_art(eid,'plan')
            plan_id=plan_art['adopted_version_id']
            gate=self.adoption_gate(plan_id)
            if gate.get('bindingPending'):
                self._continuous_adopt(cid,'plan',plan_id)
                gate=self.adoption_gate(plan_id)
            if gate['review'] is None and not gate.get('revisionAcceptance') and not gate.get('effectiveRelease'):
                self._continuous_cursor(cid,stage='plan',phase='plan_review',judgmentKind=None)
                self._continuous_submit_review(cid,plan_id,f'{cid}:plan-review:{plan_id}')
                gate=self.adoption_gate(plan_id)
            if not gate.get('effectiveRelease') and (gate['blocking'] or gate['unresolved']):
                version=next(v for v in plan_art['versions'] if v['id']==plan_id)
                self._stage_ruling(cid,'plan',version,gate)
            grids=self._grid_artwork(cid,eid,plan_id)
            self._review_board_grids(cid,eid,plan_id,grids)
            placements=self.product_placements(eid,check_prompt_refs=False)
            if placements['verified']<placements['minimum']:
                self._continuous_problem(cid,'镜头交接的商品落点未完成：对应镜头缺少商品参考绑定。')
        if production_position(cursor) <= PROGRESS.index('prompts') and cursor.get('stage') != 'prompts':
            self._continuous_cursor(cid,stage='prompts',phase='draft',judgmentKind=None)
        cursor=self._continuous_record(cid)['cursor'];art=self._continuous_art(eid,'prompts')
        if self._release_effective_manuscript(cid, art, candidate=cursor.get('promptCandidate')):
            current = self._continuous_art(eid, 'prompts')['adopted_version_id']
            self._verify_prompt_product_placements(cid, eid, self._continuous_version(current))
            self._continuous_cursor(cid, promptCandidate=current, finishingReceipt=dict(
                worksheetRefs=1, plan=self._continuous_art(eid, 'plan')['adopted_version_id'], prompts=current))
            return True
        # Only a newer candidate can supersede an adopted draft, even if an old cursor lost its receipt.
        adopted_prompts=art['adopted_version_id'] if art else None
        candidate=cursor.get('userDrafts',{}).get('prompts') or cursor.get('promptCandidate')
        if not candidate and art:
            for version in reversed(art['versions']):
                if version['id']==adopted_prompts:break
                if version['id'] not in cursor.get('ignoredVersions',[]) and (
                        version.get('source_run_id') in cursor['ownedRuns'] or version['id'] in cursor.get('ownedVersions',[])):
                    candidate=version['id']
                    break
        vid=self._resume_prompt_candidate(cid,candidate or adopted_prompts)
        if not vid:
            job=self._continuous_create(cid,'prompts',prompt_images=True)
            vid=self._written_candidate(job)
        self._set_prompt_candidate(cid,vid)
        plan=self._continuous_version(self._continuous_art(eid,'plan')['adopted_version_id'])
        from .videogroups import read
        with connect(self.db_path) as db:plan=read(db,eid,plan)
        if set(self._continuous_version(vid)['segments'])!={s['id'] for s in plan['segments']}:
            missing={s['id'] for s in plan['segments']} - self._continuous_version(vid)['segments'].keys()
            vid=self._continuous_prompt_revision(cid,vid,missing,'按已采用方案直接接续拆分后的生成段。',sync_layout=True)
        gaps=self._continuous_reference_gaps(eid,self._continuous_version(vid),cid=cid)
        if gaps:
            from . import promptbindings
            vid,remaining=promptbindings.sync_shot_scopes(self,cid,eid,vid,gaps)
            if remaining:
                vid=self._continuous_prompt_revision(cid,vid,remaining,'将已匹配的必用图落实到引用和说明，保留原镜头动作及其他段。'+dumps({sid:gaps[sid] for sid in remaining}))
        self._continuous_cursor(cid,promptCandidate=vid)
        vid=self._continuous_prepare_supplements(cid,'prompts',vid)
        self._set_prompt_candidate(cid,vid)
        vid=self._repair_prompt_notes(cid,vid)
        prod_detail, prod_segments = self._verify_prompt_product_placements(cid, eid, self._continuous_version(vid))
        if prod_detail is not None:
            if prod_segments:
                self._continuous_problem(
                    cid,
                    f'提示词未引用已登记商品参考（{prod_detail}），请仅修正对应段引用；不在此重写素材或镜头。',
                    repair_base=vid,
                    segments=prod_segments,
                )
            self._continuous_problem(cid, f'商品入景覆盖不足（{prod_detail}）：须同时有当前镜头记录、必用标记和候选提示词引用')
        vid=self._continuous_shot_observations(cid,vid)
        vid=self._continuous_prompt_checks(cid,vid)
        if vid!=adopted_prompts:
            self._continuous_adopt(cid,'prompts',vid)
        self._continuous_cursor(cid,finishingReceipt=dict(worksheetRefs=1,plan=self._continuous_art(eid,'plan')['adopted_version_id'],prompts=self._continuous_art(eid,'prompts')['adopted_version_id']))
        return True
