"""Shot-scoped expert reference corrections, retaining every original binding."""
import copy
import json

from .db import dumps, new_id, transaction
from .errors import Conflict, Rejected
from .storage import canonical, sha256_bytes


def fingerprint(value):
    return sha256_bytes(canonical(value))


def shot_basis(shot):
    return fingerprint({k:v for k,v in shot.items() if k != 'order'})


def current_plan(db, eid):
    from .workflow import binding_candidate
    working=binding_candidate.get()
    if working and working['episode']==eid:
        row=db.execute('SELECT content FROM version WHERE id=?',(working['version'],)).fetchone()
    else:
        row=db.execute("SELECT v.content FROM artifact a JOIN version v ON v.id=a.adopted_version_id WHERE a.episode_id=? AND a.stage='plan'",(eid,)).fetchone()
    return json.loads(row[0]) if row else dict(shots=[],segments=[])


def decisions(db,eid,plan):
    shots={s['id']:shot_basis(s) for s in plan.get('shots',[])}
    active=[];stale=[]
    records=db.execute("SELECT id,detail,reason FROM ai_decision WHERE episode_id=? AND kind='expert_judgment' AND json_extract(detail,'$.recordKind') IN ('reference_edit','image_replacement') AND reverted_at IS NULL ORDER BY rowid",(eid,)).fetchall()
    if not records:return active,stale
    from .imagechoices import raw_requirements
    protected={r['versionId']:set(scope_shots(r,plan)) or set(shots) for r in raw_requirements(db,eid) if r.get('selectedBy')=='user'}
    for r in records:
        detail=json.loads(r['detail'])
        for op in detail['operations']:
            valid=[s for s in op['shots'] if shots.get(s)==detail['shotBasis'].get(s) and s not in protected.get(op.get('from'),set())]
            changed=[s for s in op['shots'] if s not in valid]
            if valid:active.append(dict(op,shots=valid,decisionId=r['id']))
            if changed:stale.append(dict(op,shots=changed,decisionId=r['id'],requiresRecheck=True))
    return active,stale


def unchanged_segments(db,eid,plan):
    """A local correction does not reopen selections for unchanged storyboard units."""
    row=db.execute("SELECT detail FROM ai_decision WHERE episode_id=? AND kind='expert_judgment' AND json_extract(detail,'$.recordKind')='reference_edit' AND reverted_at IS NULL ORDER BY rowid DESC LIMIT 1",(eid,)).fetchone()
    if not row:return set()
    basis=json.loads(row[0])['shotBasis']
    return {seg['id'] for seg in plan['segments'] if all(basis.get(s['id'])==shot_basis(s) for s in plan['shots'] if s['segment']==seg['id'])}


def permitted(operations,vid,shots):
    allowed=set(shots)
    for op in operations:
        if op.get('from')==vid:allowed.difference_update(op['shots'])
        if op.get('to')==vid:allowed.update(set(op['shots']) & set(shots))
    return [s for s in shots if s in allowed]


def effective_refs(db,eid,plan,refs):
    operations,_=decisions(db,eid,plan)
    result={vid:dict(ref,shots=permitted(operations,vid,ref['shots'])) for vid,ref in refs.items()}
    for op in operations:
        vid=op.get('to')
        if not vid:continue
        shots=permitted(operations,vid,op['shots'])
        item=result.setdefault(vid,dict(assetVersionId=vid,role=op['purpose'],shots=[]))
        item['shots']=list(dict.fromkeys(item['shots']+shots))
    return {vid:ref for vid,ref in result.items() if ref['shots']}


def scope_shots(rule,plan):
    """Auto-derived segment labels are not a grant to use the image in every shot."""
    targets=rule.get('bindingBase',rule).get('targetSegments',[])
    bound=set(rule.get('shotIds',[]))
    if not targets and not bound and not rule.get('autoBindings'):
        targets=rule.get('targetSegments',[])
        if not targets and len(plan.get('segments',[]))==1:targets=[plan['segments'][0]['id']]
    return [s['id'] for s in plan.get('shots',[]) if s['id'] in bound or s['segment'] in targets]


def requirements(db,eid,plan,raw):
    operations,_=decisions(db,eid,plan)
    if not operations:return raw
    byshot={s['id']:s['segment'] for s in plan['shots']}
    refs={r['versionId']:dict(assetVersionId=r['versionId'],role=r.get('reason','参考图'),shots=scope_shots(r,plan)) for r in raw}
    effective=effective_refs(db,eid,plan,refs)
    rules={r['versionId']:copy.deepcopy(r) for r in raw}
    for vid,ref in effective.items():
        if vid not in rules:
            asset=db.execute('SELECT a.name,v.sha256 FROM asset_version v JOIN asset a ON a.id=v.asset_id WHERE v.id=?',(vid,)).fetchone()
            rules[vid]=dict(versionId=vid,name=asset['name'],sha256=asset['sha256'],selectedBy='agent',fitness='not_tested',limitations='',reason=ref['role'])
        rules[vid].update(shotIds=ref['shots'],targetSegments=sorted({byshot[s] for s in ref['shots']}),effectiveScope=True)
    # A user reference with no scope still needs ordinary matching, unless explicitly changed.
    touched={op.get(k) for op in operations for k in ('from','to')}
    return [r for vid,r in rules.items() if vid in effective or vid not in touched]


def material(wb,db,eid,plan,shot_ids):
    from .materialcontext import material_context
    selected=set(shot_ids)
    refs=wb._plan_review_refs(db,eid,plan)
    vids={vid for vid,r in refs.items() if selected.intersection(r['shots'])}
    scenes={s.get('origin',{}).get('scene') for s in plan['shots'] if s['id'] in selected}
    vids.update(r['adopted_version_id'] for r in db.execute('SELECT adopted_version_id,scene_ids FROM asset_need WHERE episode_id=? AND removed=0 AND adopted_version_id IS NOT NULL',(eid,))
                if not json.loads(r['scene_ids']) or scenes.intersection(json.loads(r['scene_ids'])))
    vids.update(r[0] for r in db.execute("SELECT asset_version_id FROM image_choice WHERE episode_id=? AND mark='adopted'",(eid,)))
    vids.update(r[0] for r in db.execute('SELECT version_id FROM episode_product WHERE episode_id=?',(eid,)))
    candidates={f'I{i}':vid for i,vid in enumerate(sorted(vids),1)}
    images=[dict(key=k,**wb.asset_version(v,db)) for k,v in candidates.items()]
    active,stale=decisions(db,eid,plan)
    from .imagechoices import raw_requirements
    required=[dict(candidate=key,shots=scope_shots(r,plan) or sorted(selected)) for r in raw_requirements(db,eid)
              if r.get('selectedBy')=='user' for key,vid in candidates.items() if vid==r['versionId']]
    return dict(candidates=[dict(key=a['key'],name=a['name'],category=a['category']) for a in images],
                shotIds=sorted(selected),directorRequired=required,activeReferenceDecisions=active,staleReferenceDecisions=stale,
                references=material_context(db,eid,[dict(assetVersionId=v,role=refs.get(v,{}).get('role','候选参考'),shots=[s for s in refs.get(v,{}).get('shots',[]) if s in selected]) for v in candidates.values()]),
                imageIds=list(candidates.values()) if selected else []),candidates


INSTRUCTION=('引用需改时可附 referenceOps 数组，每项 {"action":"add/remove/replace","shots":["给出的镜号"],'
             '"from":"需解除的候选 key（add 省略）","to":"采用的候选 key（remove 省略）",'
             '"purpose":"具体用途","reason":"原因","scope":"shots 或 segment"}。只选给定候选。'
             'scope=segment 表示明确禁止旧图在该镜所在整段携带，程序扩展范围；普通解除只影响点名镜头。'
             '有 referenceOps 时须 action=revise 并写 manuscriptChange 布尔值；纯换绑填 false，工作台执行后交你局部验收，不派写稿。'
             '若确需改正文填 true，reason 仅写正文必改事项，引用修订使用 referenceOps。不得推翻导演显式必用要求。')


def validate(answer,material):
    if not isinstance(answer,dict):return ['引用决定须为对象']
    ops=answer.get('referenceOps',[])
    if not isinstance(ops,list):return ['referenceOps 须为数组']
    if not ops:return []
    if answer.get('action')!='revise' or type(answer.get('manuscriptChange')) is not bool:return ['引用修订须 revise 并说明 manuscriptChange']
    candidates={c['key'] for c in material['candidates']}
    for op in ops:
        if not isinstance(op,dict) or op.get('action') not in ('add','remove','replace'):return ['引用操作无效']
        if not isinstance(op.get('shots'),list) or not op['shots'] or any(not isinstance(s,str) or s not in material['shotIds'] for s in op['shots']):return ['只修改本批给出的镜号']
        if len(set(op['shots']))!=len(op['shots']):return ['镜号不得重复']
        for key in ('purpose','reason'):
            if not isinstance(op.get(key),str) or not op[key].strip():return ['写明引用用途和理由']
        for key in ('from','to'):
            required=key=='from' and op['action']!='add' or key=='to' and op['action']!='remove'
            if required and (not isinstance(op.get(key),str) or op[key] not in candidates):return ['只选已有候选图片']
            if not required and op.get(key):return ['操作含不适用的图片字段']
        if op.get('from')==op.get('to') or op.get('scope','shots') not in ('shots','segment'):return ['引用替换和范围无效']
        if any(r['candidate']==op.get('from') and set(r['shots']).intersection(op['shots']) for r in material.get('directorRequired',[])):
            return ['这项解除与导演显式必用要求冲突，保留要求并调整本轮改法']
    return []


def resolve(answer,candidates,plan):
    result=[]
    for item in answer.get('referenceOps',[]):
        op=dict(item,shots=list(dict.fromkeys(item['shots'])))
        for key in ('from','to'):
            if op.get(key):op[key]=candidates[op[key]]
        if op.get('scope')=='segment':
            segments={s['segment'] for s in plan['shots'] if s['id'] in op['shots']}
            op['shots']=[s['id'] for s in plan['shots'] if s['segment'] in segments]
        result.append(op)
    return result


def record_order(wb,cid,vid,reason,detail):
    """A recovered judgment publishes the same order, even across a process exit."""
    run=wb._continuous_checkpoint(cid)
    with transaction(wb.db_path) as db:
        def save():
            ident=new_id()
            db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                       (ident,cid,run['episode_id'],'plan','expert_judgment',vid,reason,dumps(detail),wb.clock()))
            return dict(id=ident)
        return wb._command(db,f'{cid}:reference-order:'+fingerprint([vid,reason,detail]),
                           'reference_order',[vid,reason,detail],save)['id']


def apply(wb,cid,vid,order_id):
    """One transaction publishes the entire replacement; command replay does nothing."""
    run=wb._continuous_checkpoint(cid);eid=run['episode_id']
    with transaction(wb.db_path) as db:
        def execute():
            live=db.execute('SELECT state,pause_requested FROM continuous_run WHERE id=?',(cid,)).fetchone()
            if live['state']!='running' or live['pause_requested']:raise Conflict('制作已暂停，引用操作尚未执行')
            order=db.execute('SELECT * FROM ai_decision WHERE id=? AND episode_id=? AND reverted_at IS NULL',(order_id,eid)).fetchone()
            detail=json.loads(order['detail']); ops=detail['referenceOps']
            adopted=db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='plan'",(eid,)).fetchone()[0]
            if 'referencePlanBase' in detail and detail['referencePlanBase']!=adopted:
                raise Conflict('导演已改变分镜采用版，先按当前版本核对引用操作')
            for op in ops:
                for key in ('from','to'):
                    if op.get(key):wb._episode_image(db,eid,op[key])
            plan=json.loads(db.execute('SELECT content FROM version WHERE id=?',(vid,)).fetchone()[0])
            basis={s['id']:shot_basis(s) for s in plan['shots']}
            if any(basis.get(s)!=detail['referenceBasis'].get(s) for op in ops for s in op['shots']):raise Conflict('点名镜头已变化，需专家重新确认引用范围')
            from .imagechoices import raw_requirements
            for rule in raw_requirements(db,eid):
                if rule.get('selectedBy')!='user':continue
                protected=set(scope_shots(rule,plan)) or set(basis)
                if any(op.get('from')==rule['versionId'] and protected.intersection(op['shots']) for op in ops):raise Rejected('引用操作与导演显式必用要求冲突，请专家按现有要求重新决定')
            before=wb._plan_review_refs(db,eid,plan)
            ident=new_id()
            db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',(ident,cid,eid,'plan','expert_judgment',vid,order['reason'],dumps(dict(recordKind='reference_edit',orderId=order_id,operations=ops,shotBasis=basis)),wb.clock()))
            after=wb._plan_review_refs(db,eid,plan)
            targets={s for op in ops for s in op['shots']} or {s['id'] for s in plan['shots'] if s['segment'] in detail.get('segments',[])}
            trim=lambda refs:{k:dict(v,shots=[s for s in v['shots'] if s in targets]) for k,v in refs.items() if targets.intersection(v['shots'])}
            receipt=dict(decisionId=ident,orderId=order_id,versionId=vid,before=trim(before),after=trim(after),shots=sorted(targets))
            db.execute("UPDATE ai_decision SET detail=json_set(detail,'$.execution',json(?)) WHERE id=?",(dumps(receipt),ident))
            return receipt
        return wb._command(db,f'{cid}:references:{order_id}:{vid}','expert_reference_edit',[vid,order_id],execute)


def binding_basis(db,eid,plan,segments):
    from .imagechoices import requirements
    scope=set(segments); shots={s['id'] for s in plan['shots'] if s['segment'] in scope}
    rules=[r for r in requirements(db,eid,plan) if shots.intersection(r['shotIds']) or scope.intersection(r['targetSegments']) or not r['shotIds'] and not r['targetSegments']]
    ids={r['versionId'] for r in rules}
    products=[dict(r) for r in db.execute('SELECT version_id,source FROM episode_product WHERE episode_id=?',(eid,)) if r['version_id'] in ids]
    cast=[dict(r) for r in db.execute('SELECT * FROM cast_cell WHERE episode_id=?',(eid,)) if r['segment_id'] in scope]
    script=db.execute("SELECT v.content FROM artifact a JOIN version v ON v.id=a.adopted_version_id WHERE a.episode_id=? AND a.stage='script'",(eid,)).fetchone()
    script=json.loads(script[0]) if script else {}
    scenes={s.get('origin',{}).get('scene') for s in plan['shots'] if s['id'] in shots}
    from .decisions import decision_entries
    return fingerprint(dict(shots=[s for s in plan['shots'] if s['id'] in shots],
                            segments=[s for s in plan['segments'] if s['id'] in scope],rules=rules,products=products,cast=cast,
                            scriptScenes=[s for s in script.get('scenes',[]) if s['id'] in scenes],
                            scriptSegments=[s for s in script.get('shootingSegments',[]) if s['id'] in scope],
                            directorDecisions=decision_entries(db,eid,'plan')))


def input_errors(db,eid,plan,segments):
    operations,_=decisions(db,eid,plan)
    errors=[]
    for sid,entry in segments.items():
        if not isinstance(entry,dict):continue
        shots=[s['id'] for s in plan['shots'] if s['segment']==sid]
        for ref in entry.get('refs',[]):
            if not isinstance(ref,dict):continue
            vid=ref.get('assetVersionId');claimed=ref.get('shots') or shots
            allowed=permitted(operations,vid,claimed)
            if not allowed or ref.get('shots') and set(claimed)-set(allowed):
                errors.append(f'{sid} 的参考图仍包含专家已解除的镜头用途：'+str(ref.get('label','图片')))
    return errors
