"""Continuous-only supplement decisions; manual adoption remains unchanged."""
import json
from .db import connect, transaction, dumps, new_id
from .storage import canonical, sha256_bytes
from .errors import row
from . import supplements, timeline


class ContinuousSupplements:
    def _supplement_judgment(self,cid,stage,existing,new,content):
        scenes=set(new.get('scenes',[]))
        context=dict(existing=existing,new=new,candidate=dict(scenes=[
            s for s in content.get('scenes',[]) if s.get('id') in scenes]))
        instruction=('判断两条制作补充是否真的冲突；若冲突，继承已登记结论，不能用下游新补充替换旧事实。'
                     '结合各自场次和时间；不同场次或时间可以同时成立。reply 只返回 JSON：'
                     '{"conflict":true|false,"keep":"existing|new|both","reason":"一句话"}。'
                     '不冲突时 keep=both，冲突时只能 existing。')
        def validate(result):
            if not isinstance(result,dict):return ['返回须为 JSON 对象']
            if type(result.get('conflict')) is not bool:return ['conflict 须为布尔值']
            if not isinstance(result.get('reason'),str) or not result['reason'].strip():return ['缺少 reason 理由']
            allowed=('existing',) if result['conflict'] else ('both',)
            if result.get('keep') not in allowed:return ['keep 与 conflict 不匹配']
            return []
        obj_id=str(existing.get('id') or existing.get('subject') or 'supplement')+':'+str(new.get('subject') or '')
        decision,_=self._continuous_bounded_json(cid,'制作补充冲突判断',obj_id,instruction,context,validate,stage=stage)
        return decision

    def _continuous_prepare_supplements(self,cid,stage,vid):
        if stage not in supplements.STAGES:return vid
        eid=self._continuous_record(cid)['episode_id']
        for revision in range(2):
            with connect(self.db_path) as db:
                content=json.loads(row(db,'SELECT content FROM version WHERE id=?',vid)['content'])
                records=supplements.active(db,eid)
                existing = [r for r in records if r["origin_version_id"] != vid or r["state"] == "confirmed"]
            rewritten=False
            claims = content.get("supplements", [])
            for index, raw in enumerate(claims if isinstance(claims, list) else [claims], 1):
                item = supplements.registry_item(raw)
                if not item["subject"] or not item["statement"] or not item["scenes"]:
                    continue
                if any(r.get("state") == "confirmed" and supplements.fact(r) == supplements.fact(item)
                       for r in existing):
                    continue
                for old in existing:
                    if not supplements.overlaps(old,item):
                        continue
                    with connect(self.db_path) as db:
                        decision = supplements.ruling(db,eid,vid,old,item)
                    if decision is None:
                        decision=self._supplement_judgment(cid,stage,old,item,content)
                        self._continuous_log(cid,stage,'confirm_supplement',old.get('id',vid),decision['reason'],
                                             dict(versionId=vid,existing=old,new=item,judgment=decision))
                    if decision['keep']=='both':
                        continue  # Retain each fact with its own scope. No rename request.
                    if revision:
                        self._continuous_problem(cid,'制作补充修订后仍与登记说法不同：'+old['statement']+'；'+item['statement'])
                    with transaction(self.db_path) as db:
                        if not any(supplements.fact(supplements._record(r)) == supplements.fact(item) for r in db.execute(
                                "SELECT * FROM production_supplement WHERE episode_id=? AND origin_version_id=? AND state='rejected'",
                                (eid,vid))):
                            self._insert_supplement(db,eid,item,stage,vid,state='rejected')
                    if stage=='prompts':
                        # An editorial conflict is not a prompt-structure or reference error.
                        # Keep the expert's rejection in the registry, without editing the prompt.
                        break
                    instruction='保留已登记的制作补充，修订候选正文并移除新补充登记：'+dumps(dict(existing=old,rejected=item))
                    scope={'supplements':[str(index)]}
                    if stage=='script':
                        affected=[s['id'] for s in content.get('scenes',[]) if s['id'] in item['scenes']]
                        if affected:
                            scope['scenes']=affected
                    self._continuous_create(cid,stage,instruction,base=vid,manuscript_scope=scope,
                                            optional_fields=['scenes'] if 'scenes' in scope else ())
                    vid=self._continuous_art(eid,stage)['versions'][-1]['id']
                    rewritten=True
                    break
                else:
                    existing.append(item)
                if rewritten:
                    break
            if not rewritten:return vid
        return vid

    def _supplement_evidence(self, db, eid, item):
        """Only adopted prose and its explicit scene links can supply a missing scope."""
        source = db.execute("""SELECT v.content FROM version v JOIN artifact a ON a.adopted_version_id=v.id
                WHERE v.id=? AND a.episode_id=? AND a.stage=?""",
                (item["origin_version_id"],eid,item["origin_stage"])).fetchone()
        if not source:
            return {}
        doc = json.loads(source[0])
        script = self._adopted_content(db,eid,"script") or {}
        scenes = {r["id"] for r in script.get("scenes", [])}
        sources = timeline.segment_scenes(script)
        targets = {}
        def add(key, scope, text):
            valid = sorted(scenes.intersection(scope))
            if key and valid and isinstance(text, str) and text.strip():
                targets[key] = dict(scenes=valid, text=text)
        if item["origin_stage"] == "prompts":
            from .videogroups import read
            plan = read(db,eid,self._adopted_content(db,eid,"plan") or {})
            for sid, entry in doc.get("segments", {}).items():
                linked = [timeline.shot_scene(r, sources) for r in plan.get("shots", [])
                          if r.get("segment") == sid]
                add(sid, linked, entry.get("txt"))
        for card in doc.get("assets", []):
            add(card["id"], card.get("sceneIds", []), card.get("description"))
        for shot in doc.get("shots", []):
            add(shot["id"], [timeline.shot_scene(shot, sources)], shot.get("action"))
        for scene in doc.get("scenes", []):
            add(scene.get("id"), [scene.get("id")], scene.get("action"))
        return targets

    def _confirm_supplement_scope(self, cid, stage, item, targets):
        eid = item["episode_id"]
        facts = dict(subject=item["subject"],statement=item["statement"],sources=targets)
        basis = sha256_bytes(canonical([item["origin_version_id"], facts]))
        with connect(self.db_path) as db:
            prior = db.execute("""SELECT reason FROM ai_decision WHERE episode_id=? AND ref=?
                    AND kind='confirm_supplement' AND reverted_at IS NULL
                    AND json_extract(detail,'$.scopeBasis')=?""",(eid,item["id"],basis)).fetchone()
            if prior:
                return prior[0]
        def bind_scene(answer):
            if isinstance(answer, dict) and answer.get('action') == 'confirm':
                location = answer.get('location')
                target = targets.get(location) if isinstance(location, str) else None
                if target and len(target['scenes']) == 1:
                    return dict(answer, scene=target['scenes'][0])
            return answer
        def validate(answer):
            if not isinstance(answer,dict) or not isinstance(answer.get("reason"),str) or not answer["reason"].strip():
                return ["请说明核对依据"]
            if answer.get("action") == "pending":
                return []
            location = answer.get("location")
            target = targets.get(location) if isinstance(location,str) else None
            quote = answer.get("quote")
            if (answer.get("action") != "confirm" or not target or answer.get("scene") not in target["scenes"]
                    or not isinstance(quote,str) or not quote.strip() or quote not in target["text"]):
                return ["确认须引用所选位置的真实原句，场号必须属于该位置"]
            return []
        instruction = ("只判断这条补充能否由采用稿唯一确定适用场次，不修改正文。"
                       "有明确原句才返回 JSON，action=confirm，location 为原文位置，工作台自动继承该位置的唯一场次。"
                       "仅当位置跨场、证据能区分具体场次时用 scene 标明，"
                       "quote 为逐字引文，reason 解释对应关系。证据不足或多处可能时返回 action=pending 和 reason。")
        answer,_ = self._continuous_bounded_json(cid,"制作补充范围核对",item["id"],instruction,facts,validate,
                                                 stage=stage,normalize=bind_scene)
        with transaction(self.db_path) as db:
            current = next((r for r in supplements.active(db,eid) if r["id"]==item["id"]),None)
            if (not current or current["state"]!="proposed" or supplements.fact(current)!=supplements.fact(item)
                    or self._supplement_evidence(db,eid,item)!=targets):
                return "原稿或补充已变化，需要按最新依据核对"
            if answer["action"]=="confirm":
                scoped = dict(item,scenes=[answer["scene"]])
                problems = supplements.errors(db,eid,dict(supplements=[scoped]),version_id=item["origin_version_id"])
                if problems:
                    return "；".join(problems)
                db.execute("UPDATE production_supplement SET scenes=?,state='confirmed',decided_at=? WHERE id=?",
                           (dumps(scoped["scenes"]),self.clock(),item["id"]))
                verified = row(db,"SELECT state,scenes FROM production_supplement WHERE id=?",item["id"])
                if verified["state"]!="confirmed" or json.loads(verified["scenes"])!=scoped["scenes"]:
                    from .errors import Conflict
                    raise Conflict("补充核对结果与保存值不一致")
            detail = dict(scopeBasis=basis,versionId=item["origin_version_id"],supplement=item,evidence=answer)
            db.execute("INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)",
                       (new_id(),cid,eid,stage,"confirm_supplement",item["id"],answer["reason"],dumps(detail),self.clock()))
        return answer["reason"] if answer["action"]=="pending" else None

    def _continuous_confirm_supplements(self,cid,stage):
        if stage not in (*supplements.STAGES,"delivery"):
            return []
        eid=self._continuous_record(cid)['episode_id']
        pending = []
        for item in self.production_supplements(eid):
            if item['state']!='proposed':continue
            with connect(self.db_path) as db:
                problems = supplements.errors(db, eid, dict(supplements=[item]),
                                               version_id=item["origin_version_id"])
                source = db.execute("""SELECT v.content FROM version v JOIN artifact a ON a.id=v.artifact_id
                        WHERE v.id=? AND a.episode_id=? AND a.stage=?""",
                        (item["origin_version_id"],eid,item["origin_stage"])).fetchone()
                rows = json.loads(source[0]).get("supplements", []) if source else []
                traced = isinstance(rows,list) and any(supplements.fact(supplements.registry_item(r))
                                                       == supplements.fact(item) for r in rows)
                if not traced:
                    problems.append("制作补充缺少对应的原稿依据")
                targets = (self._supplement_evidence(db,eid,item)
                           if traced and not item["scenes"] and item["subject"].strip()
                           and item["statement"].strip() and stage in ("delivery",item["origin_stage"]) else {})
            if targets:
                reason = self._confirm_supplement_scope(cid, stage, item, targets)
                if reason:
                    pending.append(item["code"]+" "+reason)
            elif problems:
                pending.append(item["code"]+" "+"；".join(problems))
            else:
                self.decide_supplement(item['id'],'confirm',command_id=f'{cid}:supplement-confirm:{item["id"]}')
                self._continuous_log(cid,stage,'confirm_supplement',item['id'],'补充与已采用内容无冲突，按稿件确认',dict(supplement=item))
        return pending
