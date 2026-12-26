"""Small, persisted judgments using the ordinary run/retry machinery."""
import json
from .db import connect, dumps
from .storage import canonical, sha256_bytes
from . import imagechoices, referenceops, productfacts, worksheetrefs
from .productionnotes import contains_quote
from .worksheet import CATEGORIES, board_source_rows


def fingerprint(value):
    return sha256_bytes(canonical(value))


def compact_shots(plan):
    return [{k: s[k] for k in ('id','segment','origin','action','propStates','visibleRoles','camera','continuity') if k in s}
            for s in plan['shots']]


def optional_agent_reference(rule):
    base=rule.get('bindingBase',rule)
    return (rule.get('selectedBy')=='agent' and not base.get('shotIds') and not base.get('targetSegments')
            and not (set(rule.get('autoBindings',{}))-{'material'}))


class ResumeSceneSerially(Exception):
    """Resolve a pending 08 expert run through the continuous queue after the pool drains."""


def _execute_scene_judgment(wb, cid, rid, stopped):
    """A read-only 08 ruling owns its run and receipt, never the shared queue or runId."""
    from .continuous_images import cursor_lock
    from .continuous import PROGRESS, production_position
    with cursor_lock(cid):
        state = wb._continuous_checkpoint(cid)
        cursor = state["cursor"]
        if (stopped.is_set() or cursor.get("queue")
                or state.get("mode") != "fix" and production_position(cursor) > PROGRESS.index("plan")):
            raise ResumeSceneSerially()
        if rid not in cursor["ownedRuns"]:
            wb._continuous_cursor(cid, ownedRuns=[*cursor["ownedRuns"], rid])
    with connect(wb.db_path) as db:
        status = db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0]
    if status == "queued":
        wb.execute_run(rid)
        with connect(wb.db_path) as db:
            status = db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0]
    if status != "succeeded":
        raise ResumeSceneSerially()
    return rid


class ContinuousJudgments:
    def _continuous_bounded_json(self, cid, kind, object_id, instruction, materials, validate,
                                 stage='plan', fallback=None, legacy=None, *, normalize=None, scene_stop=None):
        value = self._continuous_checkpoint(cid)
        eid = value['episode_id']

        def read_answer(raw):
            try:
                from .intake import unique_pairs
                answer = json.loads(raw, object_pairs_hook=unique_pairs)
                if normalize is not None:
                    answer = normalize(answer)
                return answer, validate(answer)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                return None, ['业务 JSON 无效：'+str(exc)]

        from .continuous import PROGRESS, production_position
        from . import assetnoteexpert, corrections
        assignment = stage == 'asset_design' and kind == assetnoteexpert.MAP_KIND
        pos=production_position(value['cursor'])
        if value.get('mode')!='fix' and kind in ('选图决定','旧修图操作补齐','素材商品关联') and pos==PROGRESS.index('plan'):
            stage='plan'
        if (value.get('mode') != 'fix' and pos >= PROGRESS.index('prompts')
                and stage == 'plan' and kind in ('空镜场景选图', '素材用途匹配', '商品镜头复核',
                                                 '商品镜头安排', worksheetrefs.SELECTION)):
            from .errors import Rejected
            raise Rejected('采用分镜的上游判断已结束：' + kind, system=True)
        if stage=='delivery':
            from . import deliveryrepair
            schema=dict(type='object',properties=dict(reply=dict(type='string')),required=['reply'],additionalProperties=False)
            def valid(body):
                return isinstance(body, dict) and not read_answer(body.get('reply'))[1]
            answer,stamp=deliveryrepair.judgment(self,cid,eid,materials,instruction+' 将上述 JSON 放入 reply 字符串。',schema,valid)
            parsed = json.loads(answer['reply'])
            return (normalize(parsed) if normalize is not None else parsed), stamp
        facts = None
        if kind not in ('返修独审复看','06复述勘误','06诊断勘误') and (legacy is None or stage=='stress'):
            from . import expertrules
            with connect(self.db_path) as db:
                if expertrules.delegated(db,eid):
                    ref = materials.get('version') if isinstance(materials,dict) else None
                    facts = expertrules.context(db,eid,stage,ref=ref if isinstance(ref,str) else None)
                    if stage == 'plan':
                        from .boardsegments import scene_expert_context
                        facts = scene_expert_context(facts, materials)
        if kind == worksheetrefs.SELECTION and facts is not None:
            facts = {k: v for k, v in facts.items() if k not in ('rule', 'ruleRevision')}
        inputs = dict(protocol=1, expertRules=facts, kind=kind, instruction=instruction, materials=materials, stage=stage)
        basis = fingerprint(inputs)
        key = kind + ':' + object_id
        receipts = value['cursor'].get('judgmentReceipts', {})
        receipt = receipts.get(key, {})
        if receipt and kind in ('选图决定', '素材提醒实图核验', '局部采用后的核对', '旧修图操作补齐'):
            # Adding optional coordinates alone must not restart a paid review on resume.
            from .images import REGION_GUIDE, GRID_REGION_GUIDE
            for guide in (REGION_GUIDE, GRID_REGION_GUIDE):
                if instruction.endswith(guide):
                    old = instruction.removesuffix(guide)
                    previous = fingerprint(dict(inputs, instruction=old))
                    if receipt.get('basisHash') == previous:
                        instruction, basis = old, previous
                    break
        if stage == 'asset_design' and isinstance(materials, dict) and materials.get('productionNotes'):
            if assetnoteexpert.SYSTEM_SCOPE in instruction:
                # Only the ownership of scene numbering changed. A changed note,
                # card, expert rule or other instruction still invalidates the receipt.
                legacy_note_scope = False
                if receipt and receipt.get('basisHash') != basis:
                    previous = instruction.replace(assetnoteexpert.SYSTEM_SCOPE, assetnoteexpert.OLD_SCOPE)
                    old_basis = fingerprint(dict(inputs, instruction=previous))
                    if receipt.get('basisHash') == old_basis:
                        basis = old_basis
                        legacy_note_scope = True
                normalize = lambda answer: assetnoteexpert.bind_scenes(
                    answer, materials['productionNotes'], legacy=legacy_note_scope)
        if receipt and stage in ('stress', 'script') and receipt.get('basisHash') != basis:
            # An optional attachment alone must not redispatch a pre-upgrade decision on resume.
            from . import spcreative
            if instruction.endswith(spcreative.RULING):
                previous = instruction[:-len(spcreative.RULING)]
                old_basis = fingerprint(dict(inputs, instruction=previous))
                if receipt.get('basisHash') == old_basis:
                    instruction, basis = previous, old_basis
        def save_receipt(new_run=None):
            from .continuous_images import cursor_lock
            with cursor_lock(cid):
                cursor = self._continuous_record(cid)['cursor']
                latest = cursor.get('judgmentReceipts', {})
                latest[key] = receipt
                changes = dict(judgmentReceipts=latest)
                if scene_stop is not None and new_run and new_run not in cursor["ownedRuns"]:
                    # Also claim an unsent scene if the director pauses before
                    # the executor starts. It must not enter the general queue.
                    changes["ownedRuns"] = [*cursor["ownedRuns"], new_run]
                self._continuous_cursor(cid, **changes)

        if receipt.get('basisHash') != basis:
            if (kind == worksheetrefs.SELECTION and 'result' in receipt and 'bindingBasis' not in receipt
                    and worksheetrefs.legacy_selection_matches(self, cid, eid, receipt, inputs)):
                # Keep the original binding stamp so resuming does not rewrite the shot bindings.
                receipt = dict(receipt, bindingBasis=receipt['basisHash'], basisHash=basis)
                save_receipt()
            else:
                receipt = dict(basisHash=basis, attempts=[], round=value['cursor'].get('formatRound',0))
        if receipt.get('decisionSource')=='local_fallback' and (fallback is None or fallback()!=receipt.get('result')):
            receipt=dict(basisHash=basis, attempts=[], round=value['cursor'].get('formatRound',0)+1)
        if 'result' in receipt:
            try:cached_problems=validate(receipt['result'])
            except (ValueError,TypeError,KeyError,AttributeError) as exc:cached_problems=['缓存业务对象无效：'+str(exc)]
            if not cached_problems:return receipt['result'], receipt.get('bindingBasis', basis)
            # A result accepted by an older validator is not a current success.
            # Keep attempts/evidence and use the same bounded retry allowance.
            receipt={k:v for k,v in receipt.items() if k not in ('result','bindingBasis')}

        # The same expert response may become usable after a validator correction.
        if stage in ('plan', 'asset_design', 'stress') and kind in ('返修验收', '采用决定'):
            saved_attempts = reversed(receipt['attempts'])
        else:
            saved_attempts = receipt['attempts'][-1:] if normalize is not None else []
        for last in saved_attempts:
            if last.get('problems') and last.get('reply'):
                answer, problems = read_answer(last['reply'])
                if not problems:
                    receipt.update(result=answer, runId=last.get('actualRunId') or last['runId'],
                                   decisionSource='normalized_reply' if normalize is not None else 'expert_reply')
                    save_receipt()
                    return answer, basis

        # Each correction is a real child task. Its service-level retries belong
        # to this same decision, including after a restart or a different error.
        attempts = receipt['attempts']
        problems = []
        for attempt in range(max(3, len(attempts) + 1)):
            if scene_stop is not None and (scene_stop.is_set() or attempt):
                # The original decision owns any follow-up, even after a pause.
                raise ResumeSceneSerially()
            failure = attempts[attempt-1] if attempt else receipt.get('priorFailure', {})
            if attempt and len(attempts) <= attempt:
                prior = failure.get('actualRunId') or failure['runId']
                origin = attempts[0].get("actualRunId") or attempts[0]["runId"]
                with connect(self.db_path) as db:
                    original = db.execute("SELECT * FROM run WHERE id=?", (origin,)).fetchone()
                    latest = db.execute("SELECT * FROM run WHERE id=?", (prior,)).fetchone()
                header, digest = self.store.load_manifest(original["manifest_relpath"])
                used = attempt - 1 + int(original["format_attempts"])
                progress = None
                if used == 1 and original["format_attempts"] == 1:
                    inner = corrections.read_record(self.store.run_dir(origin), 1)
                    if (inner.get("run") == origin and inner.get("input") == digest
                            and inner.get("unreadable") and failure.get("checks", {}).get("decoded")):
                        progress = "原回复可读，已核对业务必填项"
                elif used == 1:
                    progress = corrections.business_progress(attempts[0], failure)
                decision = corrections.state(header, used, failure["problems"], progress=progress,
                    blocked=bool(receipt.get("priorFailure") or receipt.get("manualRetry")
                                 or latest["status"] != "succeeded" or original["input_hash"] != digest))
                failure["decision"] = decision
                save_receipt()
                if not decision["allowed"]:
                    if receipt.get('manualRetry') == prior or value['cursor'].get('explicitResumeRun') != prior:
                        break
                    receipt['manualRetry'] = prior
            if len(attempts) > attempt and attempts[attempt].get('problems'):
                problems = attempts[attempt]['problems']
                continue
            instruction_now=instruction
            if failure.get('problems'):
                instruction_now+='\n前次业务回复：\n'+str(failure.get('reply',''))+'\n具体校验问题：'+dumps(failure['problems'])+'\n只修正上述问题，提交符合要求的业务对象。'
            if len(attempts) <= attempt:
                art = self._continuous_art(eid, stage)
                expert = self.episode_expert(eid)
                role = 'expert'
                if kind in ('返修独审复看', '06复述勘误', '06诊断勘误'):
                    with connect(self.db_path) as db:
                        slots = {**self._kickoff(db,eid)['executor_plan'], **self._stage_executors(db,eid,stage)}
                    role, expert = 'review', slots['review']
                if kind == productfacts.LOOKUP:
                    expert = self.active_selection(dict(provider='codex'))
                options=dict(creation_role=role,executor=dict(create=expert),bounded_judgment=dict(kind=kind,materials=materials))
                if legacy is not None:
                    # Retain the original stage role, source context and image mode.
                    with connect(self.db_path) as db:
                        slots={**self._kickoff(db,eid)['executor_plan'],**self._stage_executors(db,eid,stage)}
                    options=dict(executor={k:slots[k] for k in ('create','review')},
                                 base_version_id=legacy['base'],prompt_images=legacy['prompt_images'],business_decision=True)
                    if stage=='stress':options.update(creation_role='expert',executor=dict(create=expert))
                if attempt:
                    options['correction_of'] = attempts[0]['runId']
                if assignment:
                    options['assignment_receipt'] = (cid, key, receipt)
                job = self.create_task(eid, stage, instruction_now, discussion_only=True,
                    workspace_revision=art['revision'], **options,
                    command_id=f'{cid}:judgment:{key}:{basis}:{receipt.get("round",0)}:{attempt}')
                attempts.append(dict(runId=job['runId']))
                if not assignment:
                    save_receipt(job['runId'])
            rid = attempts[attempt]['runId']
            self._continuous_cursor(cid, stage=stage, phase='judgment', judgmentKind=kind)
            if scene_stop is not None:
                actual = _execute_scene_judgment(self, cid, rid, scene_stop)
            elif assignment:
                # The assignment belongs to this selection. Do not drain other work
                # or take the last run in the episode as this judgment's answer.
                actual = self._continuous_execute(cid, rid, only_requested=True)
            else:
                self._continuous_execute(cid, rid)
                # Automatic provider switches may have replaced the original run.
                actual = self._continuous_record(cid)['cursor']['runId']
            raw = json.loads((self.store.run_dir(actual)/'result.json').read_text())['reply']
            answer, problems = read_answer(raw)
            attempts[attempt].update(actualRunId=actual, reply=raw, problems=problems,
                                     checks=corrections.business_checks(kind, answer))
            if not problems:
                receipt.update(result=answer, runId=actual)
            save_receipt()
            if not problems:
                return answer, basis
            instruction_now = instruction + '\n前次业务回复：\n' + raw + '\n具体校验问题：' + dumps(problems) + '\n只修正上述问题，提交符合要求的业务对象。'
        if fallback:
            answer=fallback()
            if not validate(answer):
                receipt.update(result=answer,decisionSource='local_fallback')
                save_receipt()
                return answer,basis
        self._continuous_problem(cid,kind + '：' + '；'.join(problems),allow_content_repair=False)

    def _continuous_image_rule(self, eid, vid):
        with connect(self.db_path) as db:
            return next((r for r in imagechoices.requirements(db, eid) if r['versionId'] == vid), None)

    def _continuous_existing_assessment(self, eid, vid):
        values = [r for r in self.image_assessments(eid) if r['version_id'] == vid]
        return values[-1]['body'] if values else None

    def _continuous_bind(self, cid, vid, shots, plan_id, source, basis, reason, expected, need_key=None):
        from . import timeline
        run=self._continuous_record(cid)
        if run['state']!='running' or run['pause_requested']:self._continuous_checkpoint(cid)
        eid=run['episode_id']
        plan_obj=self._continuous_version(plan_id)
        with connect(self.db_path) as db:
            operations,_=referenceops.decisions(db,eid,plan_obj)
        shots=referenceops.permitted(operations,vid,shots)
        if not shots:return
        by_shot_obj={s['id']:s for s in plan_obj.get('shots',[])}
        shot_basis=(expected or {}).get('shotBasis') if isinstance((expected or {}).get('shotBasis'),dict) else {}
        drifted=any(sid in by_shot_obj and sid in shot_basis and timeline.shot_fingerprint(by_shot_obj[sid])!=shot_basis[sid] for sid in shots)
        old = (expected or {}).get('autoBindings', {}).get(source, {})
        if not drifted and old.get('basisHash') == basis and old.get('shotIds') == shots and set(shots) <= set((expected or {}).get('shotIds', [])):
            return
        # Materials and the prior binding can recur across plan revisions while
        # the chosen shots differ. Identify the complete persisted operation,
        # so a previous success cannot collide with a new binding intent.
        payload = [eid, vid, shots, plan_id, source, basis, reason, expected, need_key]
        self.bind_required_image(eid, vid, shots, plan_id,
            source, basis, reason, expected,
            command_id=f'{cid}:bind:{vid}:{source}:v2:{fingerprint(payload)}',need_key=need_key)
        self._continuous_log(cid,'plan','fill_observation',vid,f'已匹配 {len(shots)} 个素材参考镜头',dict(source=source,shotIds=shots,reason=reason,basisHash=basis))

    def _continuous_empty_scene_bindings(self,cid,segments=None):
        eid=self._continuous_record(cid)['episode_id'];art=self._continuous_art(eid,'plan')
        plan=self._continuous_version(art['adopted_version_id']);shots={s['id']:s for s in plan['shots']}
        matrix=self.cast_matrix(eid);cast={r['segment']:r['cells'] for r in matrix['rows']}
        needs=[n for n in board_source_rows(self,eid) if CATEGORIES.get(n.get('kind'))=='scene' and n.get('adopted_version_id')]
        with connect(self.db_path) as db:
            rules=imagechoices.requirements(db,eid)
            operations,_=referenceops.decisions(db,eid,plan)
        pending=[]
        for seg in plan['segments']:
            sid=seg['id']
            if segments is not None and sid not in segments:continue
            group=[s for s in shots.values() if s['segment']==sid]
            ids={s['id'] for s in group}
            if seg.get('strategy')=='grid' or any(s.get('startAssetId') or s.get('endAssetId') for s in group):continue
            if any(b.get('status')=='ok' and b.get('assetVersionId') for b in cast.get(sid,{}).values()):continue
            if any(sid in r.get('targetSegments',[]) or ids.intersection(r['shotIds']) for r in rules):continue
            scenes={s.get('origin',{}).get('scene') for s in group}
            candidates=[dict(versionId=n['adopted_version_id'],title=n['title'],description=n['description']) for n in needs if scenes.intersection(n.get('scene_ids',[])) and referenceops.permitted(operations,n['adopted_version_id'],list(ids))]
            if candidates:pending.append(dict(segment=sid,shots=compact_shots(dict(shots=group)),candidates=candidates))
        if not pending:return
        for start in range(0,len(pending),6):
            chunk=pending[start:start+6]
            from .shortcodes import build_map, resolve_id
            all_cands = [c['versionId'] for p in chunk for c in p['candidates']]
            cmap, id_to_code = build_map(all_cands, prefix='I')
            tagged_chunk = [dict(p, candidates=[dict(c, code=id_to_code[c['versionId']]) for c in p['candidates']]) for p in chunk]
            def valid(answer,chunk=chunk,cmap=cmap):
                picks=answer.get('selections') if isinstance(answer,dict) else None
                if not isinstance(picks,list) or len(picks)!=len(chunk) or {p.get('segment') for p in picks if isinstance(p,dict)}!={p['segment'] for p in chunk}:
                    return ['每个待选图段须选择一张候选场景图并说明用途']
                for p in picks:
                    allowed = {c['versionId'] for row in chunk if row['segment']==p.get('segment') for c in row['candidates']}
                    vid = resolve_id(p.get('versionId') or p.get('code'), cmap, allowed)
                    if not vid or not isinstance(p.get('reason'),str) or not p['reason'].strip():
                        return ['每个待选图段须选择一张候选场景图并说明用途']
                return []
            answer,basis=self._continuous_bounded_json(cid,'空镜场景选图',','.join(p['segment'] for p in chunk),'为没有角色身份图或镜头绑定图的生成段，从已采用场景图候选中选一张最适合作为环境参考的图。只选图，不审核或重做图片。reply {"selections":[{"segment":"段号","versionId":"候选短代号如I1","reason":"用途"}]}。',dict(segments=tagged_chunk, codeMap=cmap),valid)
            for pick in answer['selections']:
                allowed = {c['versionId'] for row in chunk if row['segment']==pick.get('segment') for c in row['candidates']}
                resolved_vid = resolve_id(pick.get('versionId') or pick.get('code'), cmap, allowed) or pick['versionId']
                with connect(self.db_path) as db:expected=next((r for r in imagechoices.requirements(db,eid) if r['versionId']==resolved_vid),None)
                ids=[s['id'] for s in shots.values() if s['segment']==pick['segment']]
                prior=(expected or {}).get('autoBindings',{}).get('scene',{}).get('shotIds',[])
                self._continuous_bind(cid,resolved_vid,list(dict.fromkeys([*prior,*ids])),art['adopted_version_id'],'scene',basis,pick['reason'],expected)

    def _continuous_required_bindings(self, cid):
        eid = self._continuous_record(cid)['episode_id']
        art = self._continuous_art(eid, 'plan'); plan_id = art['adopted_version_id']
        plan = self._continuous_version(plan_id)
        shots = compact_shots(plan); byid = {s['id']: s for s in shots}
        matrix = self.cast_matrix(eid)
        identities = {v['assetVersionId'] for v in matrix['roster'].values() if v.get('assetVersionId')}
        identities.update(b.get('assetVersionId') for r in matrix['rows'] for b in r['cells'].values() if b.get('status') == 'ok')
        needs = {r.get('adopted_version_id'): r for r in board_source_rows(self,eid) if r.get('adopted_version_id')}
        with connect(self.db_path) as db:
            rules = imagechoices.requirements(db, eid)
            operations,stale=referenceops.decisions(db,eid,plan)
            accepted_edits=set()
            if operations:
                from . import revisionreview
                acceptance=revisionreview.acceptance(db,plan_id)
                if acceptance:
                    execution=acceptance.get('bindingExecution') or {}
                    accepted_edits={vid for op in operations if op['decisionId']==execution.get('decisionId')
                                    for vid in (op.get('from'),op.get('to')) if vid}
                    accepted_edits.difference_update(vid for op in stale for vid in (op.get('from'),op.get('to')))
        pending = []; expected = {}; cached = []; unresolved=[]
        saved = self._continuous_record(cid)['cursor'].get('materialJudgments', {})
        for rule in rules:
            if rule.get('autoBindings', {}).get('worksheet') and not rule['autoBindings']['worksheet'].get('inactive'):continue
            if rule['versionId'] in accepted_edits and rule['shotIds']:continue
            vid = rule['versionId']; asset = self.asset_version(vid)
            need = needs.get(vid, {})
            role_reference=CATEGORIES.get(need.get('kind')) in ('identity','state','costume') and need.get('role_id')
            # Cast creates exact identity scope; combined boards retain their existing
            # extra scope for the observation/validate_scope path, never widen it here.
            if (vid in identities or asset.get('category') == 'character') and not role_reference:continue
            if rule.get('selectedBy') != 'agent' and not rule.get('autoBindings') and not role_reference:continue
            if asset.get('grid'):continue
            known = rule.get('autoBindings', {}).get('material', {})
            existing = set(rule['shotIds'])
            if existing and existing <= byid.keys() and not known and not role_reference:continue
            candidates = shots
            details = {k: need.get(k) for k in ('title','kind','description','image_prompt','role_id','state_id','scene_ids')}
            scene_ids = need.get('scene_ids', [])
            if scene_ids:
                candidates = [s for s in candidates if s.get('origin', {}).get('scene') in scene_ids]
            # Director segment scope limits candidates; AI-derived scope does not.
            auto_segments = {s for a in rule.get('autoBindings', {}).values() for s in a.get('addedSegments', [])}
            director_targets = set(rule.get('targetSegments', [])) - auto_segments
            if director_targets:
                candidates = [s for s in candidates if s['segment'] in director_targets]
            scope_shots=[s['id'] for s in candidates]
            if CATEGORIES.get(need.get('kind')) in ('identity','state','costume') and need.get('role_id'):
                candidates=[s for s in candidates if 'visibleRoles' not in s or need['role_id'] in s['visibleRoles']]
            allowed=referenceops.permitted(operations,vid,[s['id'] for s in candidates])
            candidates=[s for s in candidates if s['id'] in allowed]
            item = dict(needKey=need.get('need_key') or vid, versionId=vid,
                purpose=details, reason=rule['reason'], limitations=rule['limitations'],
                assessment=self._continuous_existing_assessment(eid,vid), candidateShotIds=[s['id'] for s in candidates],
                scopeShotIds=scope_shots,directorRequired=rule.get('selectedBy')=='user')
            item_basis = fingerprint(dict(image=item, shots=candidates, protocol=1))
            if known.get('basisHash') == item_basis and set(known.get('shotIds', [])) <= existing and existing <= byid.keys():continue
            item['basisHash'] = item_basis
            expected[vid] = rule
            if saved.get(vid, {}).get('basisHash') == item_basis:
                cached.append((dict(item,**saved[vid]['result']),item_basis))
            else:pending.append(item)
        for item,item_basis in cached:
            if item['shotIds']:
                self._continuous_bind(cid,item['versionId'],item['shotIds'],plan_id,'material',item_basis,item['reason'],expected[item['versionId']],need_key=needs.get(item['versionId'],{}).get('need_key'))
            elif optional_agent_reference(expected[item['versionId']]):
                self.bind_required_image(eid,item['versionId'],[],plan_id,'material',fingerprint(item),item.get('unresolvedReason') or '当前镜头不用',expected[item['versionId']],command_id=f'{cid}:unused:{plan_id}:'+item['versionId']+':'+fingerprint(item))
            else:unresolved.append(item)
        if not pending:
            if unresolved:self._resolve_unmatched_required_images(cid,eid,plan_id,plan,unresolved)
            return
        self._continuous_cursor(cid, phase='judgment', judgmentKind='素材用途匹配')
        instruction='为每张素材选择适合作为生成参考的候选镜头。场次只提供候选，不证明每镜可见；propStates 不单独证明可见。不改变镜头，不编造看图证据。reply 内业务对象 {"bindings":[{"needKey":"原编号","versionId":"短代号如I1（可省）","shotIds":["候选镜头"],"reason":"依据","unresolvedReason":"无匹配时说明"}]}。'
        for start in range(0,len(pending),6):
            chunk=pending[start:start+6]
            from .shortcodes import build_map, resolve_id
            cmap, id_to_code = build_map([p['versionId'] for p in chunk], prefix='I')
            by_need = {p['needKey']: p['versionId'] for p in chunk}
            tagged_chunk = [dict(p, code=id_to_code[p['versionId']]) for p in chunk]
            chunk_shot_ids={sid for p in chunk for sid in p['candidateShotIds']}
            material = dict(images=tagged_chunk, codeMap=cmap, shots=[s for s in shots if s['id'] in chunk_shot_ids],referenceDecisions=operations,
                            referenceUse={s['id']:s.get('referenceUse') for s in plan['segments'] if any(byid[k]['segment']==s['id'] for k in chunk_shot_ids)})
            def _resolve_binding_vid(item, by_need=by_need, cmap=cmap):
                raw = item.get('versionId') or item.get('code')
                if raw:
                    resolved = resolve_id(raw, cmap, set(by_need.values()))
                    if resolved:
                        return resolved
                return by_need.get(item.get('needKey', ''))
            def validate(answer,chunk=chunk,by_need=by_need,cmap=cmap):
                if not isinstance(answer,dict) or not isinstance(answer.get('bindings'),list):return ['bindings 须为数组']
                items = answer['bindings']; keys = [(p['needKey'],p['versionId']) for p in chunk]
                if len(items)!=len(keys) or any(not isinstance(i,dict) for i in items):return ['每张素材须有且只有一个结果']
                if sorted((i.get('needKey',''), _resolve_binding_vid(i, by_need, cmap) or '') for i in items)!=sorted(keys):return ['素材编号或版本缺失、重复或不属于请求']
                errors=[]
                for item in items:
                    vid = _resolve_binding_vid(item, by_need, cmap)
                    src=next(p for p in chunk if p['versionId']==vid)
                    chosen=item.get('shotIds')
                    if not isinstance(chosen,list) or any(not isinstance(s,str) for s in chosen) or len(set(chosen))!=len(chosen) or set(chosen)-set(src['candidateShotIds']):errors.append(item['needKey']+'：镜头编号无效')
                    elif not chosen and (not isinstance(item.get('unresolvedReason'),str) or not item['unresolvedReason'].strip()):errors.append(item['needKey']+'：未匹配须说明原因')
                    elif chosen and (not isinstance(item.get('reason'),str) or not item['reason'].strip()):errors.append(item['needKey']+'：缺用途依据')
                return errors
            answer,basis=self._continuous_bounded_json(cid,'素材用途匹配',','.join(p['versionId'] for p in chunk),instruction,material,validate)
            resolved_bindings = [dict(item, versionId=_resolve_binding_vid(item, by_need, cmap)) for item in answer['bindings']]
            saved=self._continuous_record(cid)['cursor'].get('materialJudgments', {})
            for item in resolved_bindings:
                saved[item['versionId']]=dict(basisHash=next(p['basisHash'] for p in chunk if p['versionId']==item['versionId']),result=item)
            self._continuous_cursor(cid,materialJudgments=saved)
            self._continuous_checkpoint(cid)
            current_needs={n['need_key']:n.get('adopted_version_id') for n in board_source_rows(self,eid)}
            if any(p['needKey'] in current_needs and current_needs[p['needKey']]!=p['versionId'] for p in chunk):
                from .continuous import UserChange
                raise UserChange()
            for item in resolved_bindings:
                if not item['shotIds']:
                    rule=expected[item['versionId']]
                    if optional_agent_reference(rule):
                        self.bind_required_image(eid,item['versionId'],[],plan_id,'material',fingerprint(item),item.get('unresolvedReason') or '当前镜头不用',expected[item['versionId']],command_id=f'{cid}:unused:{plan_id}:'+item['versionId']+':'+fingerprint(item))
                    else:unresolved.append(dict(next(p for p in chunk if p['versionId']==item['versionId']),**item))
                    continue
                self._continuous_bind(cid,item['versionId'],item['shotIds'],plan_id,'material',next(p['basisHash'] for p in chunk if p['versionId']==item['versionId']),item['reason'],expected[item['versionId']],need_key=needs.get(item['versionId'],{}).get('need_key'))
        if unresolved:self._resolve_unmatched_required_images(cid,eid,plan_id,plan,unresolved)

    def _resolve_unmatched_required_images(self,cid,eid,plan_id,plan,items,*,binding_basis=None):
        """An expert resolves the scope conflict before any manuscript or binding edit."""
        from .materialcontext import material_context
        from .errors import Conflict
        from .deliverybindings import _owner
        stage=_owner(self,cid)
        shots={s['id']:s for s in plan['shots']}
        # Same small batches as matching, with only the affected segment evidence.
        for start in range(0,len(items),6):
            chunk=items[start:start+6];byid={v['versionId']:v for v in chunk}
            from .shortcodes import build_map, resolve_id
            cmap, id_to_code = build_map(list(byid), prefix='I')
            tagged_chunk = [dict(v, code=id_to_code[v['versionId']]) for v in chunk]
            scope={s for v in chunk for s in v['scopeShotIds']}
            with connect(self.db_path) as db:
                refs=material_context(db,eid,[dict(assetVersionId=v['versionId'],role='待匹配必用图',shots=v['scopeShotIds']) for v in chunk])
            material=dict(images=tagged_chunk,codeMap=cmap,shots=[s for s in plan['shots'] if s['id'] in scope],references=refs,imageIds=list(byid))
            def validate(answer, cmap=cmap, byid=byid):
                values=answer.get('resolutions') if isinstance(answer,dict) else None
                if not isinstance(values,list) or any(not isinstance(v,dict) for v in values):return ['resolutions 须为对象数组']
                resolved_keys = [resolve_id(v.get('versionId') or v.get('code'), cmap, set(byid)) or '' for v in values]
                if sorted(resolved_keys)!=sorted(byid):return ['逐一决定本批必用图，不遗漏或增加图片']
                for v, vid in zip(values, resolved_keys):
                    src=byid[vid];action=v.get('action')
                    if action not in ('drop_requirement','bind_shots','revise_plan'):return ['action 须为 drop_requirement/bind_shots/revise_plan']
                    if not isinstance(v.get('reason'),str) or not v['reason'].strip():return ['reason 须说明具体依据与最小改法']
                    if action=='drop_requirement':
                        if src['directorRequired']:return ['不能解除导演显式必用要求']
                        if not src.get('dropShotIds',src['scopeShotIds']):return ['无现有范围可解除，须核对具体分镜段']
                    elif action=='bind_shots':
                        selected=v.get('shots')
                        if not isinstance(selected,list) or not selected or any(not isinstance(s,str) or s not in src['candidateShotIds'] for s in selected):return ['shots 只选该图现有合法候选镜头']
                        if set(src.get('requiredSegments',[])) - {shots[s]['segment'] for s in selected}:
                            return ['每个仍有效的导演指定目标段都须保留']
                    else:
                        segments=v.get('segments');allowed={shots[s]['segment'] for s in src['scopeShotIds']}
                        if not isinstance(segments,list) or not segments or any(not isinstance(s,str) or s not in allowed for s in segments):return ['segments 只列冲突范围内确需修改的拍摄段']
                return []
            answer,_=self._continuous_bounded_json(cid,'未匹配必用图裁决',fingerprint([plan_id,list(byid)]),
                '核对必用图与当前镜头用途的冲突，先独立决定再执行。不复审图片质量，不因有一张图就新增剧情。'
                'reply {"resolutions":[{"versionId":"本批图短代号如I1","action":"drop_requirement/bind_shots/revise_plan","reason":"具体依据与最小改法","shots":[],"segments":[]}]}。'
                'drop_requirement 仅可解除非导演显式必用图在 dropShotIds（未列时为 scopeShotIds）内的要求；bind_shots 仅选 candidateShotIds；'
                '确需改正文才选 revise_plan，点名 segments，保留导演决定和采用剧情。',material,validate,stage=stage)
            self._continuous_checkpoint(cid)
            if self._continuous_art(eid,'plan')['adopted_version_id']!=plan_id:raise Conflict('分镜采用版已变化，重新核对用途冲突')
            ops=[];segments=set();instructions=[]
            for v in answer['resolutions']:
                vid = resolve_id(v.get('versionId') or v.get('code'), cmap, set(byid)) or v['versionId']
                src=byid[vid]
                if v['action']=='revise_plan':segments.update(v['segments']);instructions.append(v['reason'])
                else:
                    dropping=v['action']=='drop_requirement'
                    ops.append(dict(action='remove' if dropping else 'add',shots=src.get('dropShotIds',src['scopeShotIds']) if dropping else v['shots'],
                        **({'from':vid} if dropping else {'to':vid}),purpose=src['reason'] or '素材参考',reason=v['reason']))
            reason='；'.join(instructions) if instructions else '；'.join(v['reason'] for v in answer['resolutions'])
            detail=dict(decision='revise',referenceOps=ops,manuscriptChange=bool(segments),segments=sorted(segments),
                referencePlanBase=plan_id,referenceBasis={s['id']:referenceops.shot_basis(s) for s in plan['shots']},versionId=plan_id)
            if binding_basis is not None:
                from .workflow import binding_candidate
                working=binding_candidate.get()
                if working and working['episode']==eid:detail['referencePlanBase']=working['base']
                gate=self.adoption_gate(plan_id)
                detail.update(review=gate['review'],acceptance=gate.get('revisionAcceptance'))
                if not segments:
                    detail.update(expectedBindingBasis=binding_basis,segments=sorted({shots[s]['segment'] for s in scope}))
            if segments and stage != 'plan':
                self._continuous_problem(cid,reason,stage=stage,segments=sorted(segments))
            oid=referenceops.record_order(self,cid,plan_id,reason,detail)
            if binding_basis is not None and not segments:
                referenceops.apply(self,cid,plan_id,oid)
                continue
            self._continuous_problem(cid,reason,stage='plan',repair_base=plan_id,segments=sorted(segments),expert_revision=True,repair_decision=oid)

    def _continuous_reference_props(self, cid, sid, ref, shots, assessed, identity_roles=(), prompt_text="", usage_conclusion=None):
        """Align observation identifiers, keeping raw evidence and real state conflicts."""
        props = assessed['props']
        states = {}
        for shot in shots:
            for key,value in shot.get('propStates',{}).items():states.setdefault(key,set()).add(value)
        used = {key for shot in shots if shot['id'] in ref.get('shots',[]) for key in shot.get('propStates',{})}
        expected = {s['id'] for s in shots if set(s.get('visibleRoles',[])) & set(identity_roles)}
        extra = set(ref.get('shots',[]))-expected if identity_roles else set()
        if not extra and all(k in used and states.get(k)=={v} for k,v in props.items()):
            return props, False, None
        instruction=('本步仅整理观察编号与当前引用范围，继承 usageConclusion 已通过的用途结论，不重新评选图片或要求换图。'
            '每个原 props 必须保留一个 mapping：source、target、mode、reason；原始观察不会被删除。'
            'target 只能选择 usedPropIds 中不重复的编号；编号不同但确为同一物体时映射到已有编号，不得冒用别的物体编号。'
            'state 保留原观察状态；appearance 仅在本次只借外形颜色材质且观察支持时使用。'
            'background 表示本次不承担道具状态参考，并非物理背景或删除物体；target 必须为空字符串。'
            '身份图附带饰物、服饰配件、包袋或环境物，若当前正文及作用镜头未借用其动作或状态，可用 background，保留观察及用途限制。'
            '不能仅因缺少登记编号就忽略物体。若当前正文或作用镜头确实借用该物体且没有可映射编号，使用 unresolved，target 为空，'
            '另填 shotId 和 quote（该镜头 action 或当前 promptText 中的逐字原句），reason 说明缺失关系；不要伪造编号或反复提交无效 state。'
            'reply 业务对象 {"mappings":[{"source":"原编号","target":"方案编号","mode":"state","reason":"具体证据"}],'
            '"combined":false,"otherUses":{}}。身份与道具组合图的额外镜头须逐镜用 otherUses 映射到方案道具编号，combined=true；普通图片 otherUses 留空。')
        materials=dict(segment=sid, reference={k:ref[k] for k in ('assetVersionId','shots','role') if k in ref}, assessment=assessed, shots=compact_shots(dict(shots=shots)),
                       identityRoles=list(identity_roles), extraShotIds=sorted(extra), usedPropIds=sorted(used),
                       promptText=prompt_text, usageConclusion=usage_conclusion)
        def validate(answer):
            if not isinstance(answer,dict) or not isinstance(answer.get('mappings'),list):return ['mappings 须为数组']
            mappings=answer['mappings']
            if any(not isinstance(m,dict) for m in mappings):return ['mapping 须为对象']
            if sorted(m.get('source','') for m in mappings)!=sorted(props):return ['每个观察道具须有且只有一个映射']
            errors=[];targets=set()
            for m in mappings:
                key=m.get('target');mode=m.get('mode');source=m['source']
                if mode not in ('state','background','appearance','unresolved') or not isinstance(m.get('reason'),str) or not m['reason'].strip():errors.append(source+'：缺用途判断和依据');continue
                if mode=='unresolved':
                    shot=next((s for s in shots if s['id']==m.get('shotId') and s['id'] in ref.get('shots',[])),None)
                    quote=m.get('quote')
                    if key!='' or not shot or not isinstance(quote,str) or not quote.strip() or not (contains_quote(prompt_text,quote) or contains_quote(shot.get('action',''),quote)):
                        errors.append(source+'：未匹配用途须提供作用镜头 shotId、正文或该镜头 action 的逐字 quote，target 为空')
                elif mode=='background':
                    if key!='' or source in used:errors.append(source+'：不能将当前镜头使用的道具隐藏为背景')
                elif key not in used or key in targets:errors.append(source+'：target 须为 usedPropIds 中不重复的编号；仅不承担本段状态参考的附带物用 background 且 target 为空；真实缺失映射用 unresolved 并引用镜头原句')
                else:targets.add(key)
                if source in used and key!=source:errors.append(source+'：已有精确编号不可改成其他道具')
            other=answer.get('otherUses')
            if type(answer.get('combined')) is not bool or not isinstance(other,dict):errors.append('combined/otherUses 格式无效')
            elif set(other)!=extra or any(v not in targets or v not in next(s for s in shots if s['id']==k).get('propStates',{}) for k,v in other.items() if k in extra):errors.append('组合图额外用途须逐镜对应图内与该镜头道具')
            elif extra and not answer['combined']:errors.append('额外身份用途须有组合图证据')
            return errors
        answer,basis=self._continuous_bounded_json(cid,'引用用途核对',sid+':'+assessed['versionId'],instruction,materials,validate,stage='prompts')
        unresolved=[m for m in answer['mappings'] if m['mode']=='unresolved']
        if unresolved:
            self._continuous_problem(cid,sid+' 的引用道具缺少对应关系：'+'；'.join(m['source']+' / '+m['shotId']+'：'+m['reason']+'；原句：'+m['quote'] for m in unresolved))
        aligned={m['target']:('仅外观' if m['mode']=='appearance' else props[m['source']]) for m in answer['mappings'] if m['mode']!='background'}
        self._continuous_log(cid,'prompts','fill_observation',assessed['versionId'],'保留原始观察，核对道具编号与参考用途',dict(segment=sid,basisHash=basis,mappings=answer['mappings']))
        return aligned,answer['combined'],answer['otherUses'] or None

    def _continuous_reference_gaps(self, eid, content, *, cid=None):
        """A finishing receipt cannot hide newly changed required scope."""
        with connect(self.db_path) as db:
            from .videogroups import read
            plan=read(db,eid,self._adopted_content(db,eid,'plan') or {})
            rules=imagechoices.requirements(db,eid,plan)
            ops,_=referenceops.decisions(db,eid,plan)
        byid={s['id']:s['segment'] for s in plan.get('shots',[])}
        if cid:
            from . import promptbindings, promptdraft
            from .errors import PromptBindingRequired
            shots={s['id']:s for s in plan['shots']}
            segments={s['id'] for s in plan['segments']}
            if any(set(r['shotIds'])-shots.keys()
                   or set(r['targetSegments'])-segments or not (r['shotIds'] or r['targetSegments']) for r in rules):
                try:
                    promptdraft.draft(self,eid,bindings_only=True)
                except PromptBindingRequired as exc:
                    promptbindings.repair_scaffold(self,cid,eid,exc)
                    return self._continuous_reference_gaps(eid,content)
        gaps={}
        for rule in rules:
            required={byid[s] for s in rule['shotIds'] if s in byid} | set(rule['targetSegments'])
            for sid in required:
                refs=content.get('segments',{}).get(sid,{}).get('refs',[])
                matching=[]
                for ref in refs:
                    if ref.get('kind')=='image' and self.asset_version(ref['assetVersionId'])['sha256']==rule['sha256']:matching.append(ref)
                expected={s for s in rule['shotIds'] if byid.get(s)==sid}
                if not matching or (expected and not any(expected<=set(r.get('shots',[])) for r in matching)):
                    gaps.setdefault(sid,[]).append(dict(versionId=rule['versionId'],name=rule['name'],shotIds=sorted(expected),reason=rule['reason']))
        watched={r['versionId'] for r in rules} | {op.get('from') for op in ops}
        for sid,entry in content.get('segments',{}).items():
            for ref in entry.get('refs',[]):
                if ref.get('kind')!='image' or ref['assetVersionId'] not in watched:continue
                claimed=ref.get('shots') or [s for s in byid if byid[s]==sid]
                if (any(byid.get(s)!=sid for s in claimed)
                        or set(claimed)-set(referenceops.permitted(ops,ref['assetVersionId'],claimed))):
                    if not any(i['versionId']==ref['assetVersionId'] for i in gaps.get(sid,[])):
                        gaps.setdefault(sid,[]).append(dict(versionId=ref['assetVersionId'],reason='本段仍有过期的镜头引用'))
        return gaps
