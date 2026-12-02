"""Continuous-only supplement decisions; manual adoption remains unchanged."""
import json
from .db import connect, transaction, dumps
from .errors import row
from . import supplements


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
                existing={r['subject']:r for r in records if r['origin_version_id']!=vid}
                existing.update({r['subject']:r for r in records if r['state']=='confirmed'})
            rewritten=False
            for index,item in enumerate(content.get('supplements',[]),1):
                old=existing.get(item.get('subject')) if isinstance(item,dict) else None
                if not old or old['statement']==item.get('statement'):continue
                decision=self._supplement_judgment(cid,stage,old,item,content)
                self._continuous_log(cid,stage,'confirm_supplement',old['id'],decision['reason'],dict(existing=old,new=item,judgment=decision))
                if revision:
                    self._continuous_problem(cid,'制作补充修订后仍与登记说法不同：'+old['statement']+'；'+item['statement'])
                if decision['keep']=='existing':
                    with transaction(self.db_path) as db:
                        self._insert_supplement(db,eid,item,stage,vid,state='rejected')
                    instruction='保留已登记的制作补充，修订候选正文并移除新补充登记：'+dumps(dict(existing=old,rejected=item))
                else:
                    instruction='两条补充在各自场次成立；保留正文事实，将新补充 subject 改为更具体的对象.属性（区分场次），避免与旧补充同名：'+dumps(dict(existing=old,new=item))
                scope={'supplements':[str(index)]}
                if decision['keep']=='existing' and stage=='script':
                    affected=[s['id'] for s in content.get('scenes',[]) if s['id'] in item['scenes']]
                    if affected:
                        scope['scenes']=affected
                self._continuous_create(cid,stage,instruction,base=vid,manuscript_scope=scope)
                vid=self._continuous_art(eid,stage)['versions'][-1]['id'];rewritten=True
                break
            if not rewritten:return vid
        return vid

    def _continuous_confirm_supplements(self,cid,stage):
        if stage not in supplements.STAGES:return
        eid=self._continuous_record(cid)['episode_id']
        for item in self.production_supplements(eid):
            if item['state']!='proposed':continue
            self.decide_supplement(item['id'],'confirm',command_id=f'{cid}:supplement-confirm:{item["id"]}')
            self._continuous_log(cid,stage,'confirm_supplement',item['id'],'补充与已采用内容无冲突，按稿件确认',dict(supplement=item))
