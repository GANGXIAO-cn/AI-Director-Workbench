"""07 image assessments with frozen image bytes and the approved local method."""
import json
import re
from .db import connect, transaction, dumps, new_id
from .errors import Conflict, Rejected, row
from io import BytesIO
from PIL import Image
from .images import image_attachment
from .worksheet import CATEGORIES

ASSESS_EDGE=1280


def submitted_orders(wb, db, eid, version_ids):
    """Only a successful order for this exact image can supply its prompt."""
    orders = {}
    for vid in version_ids:
        req = db.execute(
            "SELECT r.ordinal,r.replaces_id,b.spec FROM image_request r JOIN image_batch b ON b.id=r.batch_id "
            "WHERE r.asset_version_id=? AND b.episode_id=? AND r.state='succeeded'", (vid,eid)).fetchone()
        if req is None:
            continue
        spec = json.loads(req["spec"])
        index = wb._original_ordinal(req)-1
        item = spec["items"][index]
        orders[vid] = dict(prompt=item["prompt"], references=item.get("inputs", []))
    return orders


def image_prompt_body(reply):
    try:
        answer = json.loads(reply)
    except (TypeError, ValueError) as exc:
        raise ValueError('修图回包须为包含 prompt 的 JSON 对象') from exc
    prompt = answer.get('prompt') if isinstance(answer, dict) else None
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('修图回包的 prompt 为空，须补齐可直接生成的画面描述')
    prompt = prompt.strip()
    if (prompt.startswith(('{', '[', '```')) or
            any(label in prompt for label in ('上一轮实际评估，修正指出的问题：', '按原用途修正明显缺陷：'))):
        raise ValueError('修图回包的 prompt 须直接写画面描述，去掉包裹格式与评估说明')
    return prompt


def assess_attachment(name,data,*,preserve_detail=False):
    """实测 136：看图评估只需判断能否用，先把长边缩到 1280 再传，减少上传量与断线。"""
    try:
        with Image.open(BytesIO(data),formats=('PNG','JPEG')) as source:
            if preserve_detail:
                # Storyboard review needs the original pixel resolution (including
                # small props/text and multi-view sheets). Never resize or flatten
                # transparency; keep already compressed JPEGs without another pass.
                if source.format == 'JPEG' or source.mode not in ('RGB', 'L') or source.info.get('transparency') is not None:
                    return image_attachment(name,data)
                out=BytesIO()
                source.save(out,'JPEG',quality=95,subsampling=0,optimize=True,
                            icc_profile=source.info.get('icc_profile'),exif=source.info.get('exif',b''))
                compressed=out.getvalue()
                return image_attachment(name,compressed if len(compressed)<len(data) else data)
            if max(source.size)<=ASSESS_EDGE:return image_attachment(name,data)
            image=source.convert('RGB');image.thumbnail((ASSESS_EDGE,ASSESS_EDGE),Image.LANCZOS)
            out=BytesIO();image.save(out,'JPEG',quality=90)
            return image_attachment(name,out.getvalue())
    except (ValueError,OSError,SyntaxError,Image.DecompressionBombError):
        return image_attachment(name,data)
from . import unifiedmethods, postimage
from .methodpack import method_entries

CONTRACT='''审核范围仅为当前指定用途：身份图不证明姿态；环境图不证明动作、运行或声音；外观图不证明开场或接触。
07 只看画面上影响用途的明显穿帮；原图未提供尺寸时，尺寸未知不构成缺陷，不据此退回或补图。
07 道具外观基准不承担最终镜头的精确读数：细刻度、指针角度、微小文字和装饰差异写 minor，直接 limited/usable，不升级为关键因果问题，不要求为这些小差异修图。不能因剧情未来有特写就把外观基准升级为最终特写成片。
轻微背景差异默认保留使用，写 minor；limited 是可用结论，不要求升级为完美。遮挡或看不清不等于结构错误，动态未测单列而不据此 blocked。
只有明确身份错配、明确畸形或实质破坏当前用途的结构错误才列 critical，并写明可见位置及实际影响。props 仅记录观察，不是必须绑定的剧情道具清单。
实际打开候选图和角色对照图，按 image_assess.md 评估当前用途。只返回 JSON 数组，每张候选恰一项，按当前用途的优先顺序排列，最好在前。
每项含 versionId、verdict（usable/limited/blocked）、value、fitness、critical、minor、observation、props、recommendRequired（布尔）、reason。
critical 每项含 type（identity/anatomy/usage）、where、text；minor 每项含 where、text。critical 非空时 verdict 必须 blocked。不影响本次用途的轻微差异只写 minor，不升级为 usage。value、fitness、observation、reason 均为非空文字。
props 是道具 ID 到实际可见状态的对象，ID 只用小写字母开头的字母、数字、下划线或连字符。不能确认的内容如实写明，不用提示词代替所见。输入的用户已接受问题仍保留原观察，不伪称修复。'''


COARSE = """07 原图没有尺寸时记录无法确认，专家按现有素材取舍，禁止据此退回、估算尺寸或要求证明图。按每张图声明的用途和时刻核对：开场图看开场，过程图与九宫格看对应镜头时刻；只看每张图是否是需要的东西、本身是否有明显缺陷（如有角色对照图，核对是否是对应角色，不核对细节完全一致）。单图只看大体主体与机位，除明确承担人物站位的大场景外，不核空间细节。九宫格整图看关键过程，不逐格扣细节。不要对照剧本、不要排名、不检查商品是否在空景。"""
COARSE_REPLY = "每个版本一项 JSON 数组：versionId（填短代号如 I1）、verdict（usable 或 blocked）；只有 blocked 须写 defect（明显缺陷的位置和影响）；usable 时可附简短 observation（画面观察）和 minor（不影响当前用途、可交给后续沿用的轻微差异数组，每项含 where 和 text）。"
COARSE += COARSE_REPLY


def _normalize_assessed_items(items, ids, code_to_id=None):
    from .shortcodes import build_map, resolve_id, single_target_omittable
    if not isinstance(items, list) or len(items) != len(ids) or any(not isinstance(x, dict) for x in items):
        return None
    cmap = code_to_id if isinstance(code_to_id, dict) else build_map(list(ids), prefix="I")[0]
    id_set = set(ids)
    omittable = single_target_omittable(list(ids))
    normalized = []
    for x in items:
        raw = x.get("versionId") or x.get("code")
        if (raw is None or (isinstance(raw, str) and not raw.strip())) and omittable:
            resolved = ids[0]
        else:
            resolved = resolve_id(raw, cmap, id_set)
        if not resolved:
            return None
        normalized.append(dict(x, versionId=resolved))
    return normalized


def coarse_results(items, ids, code_to_id=None):
    normalized = _normalize_assessed_items(items, ids, code_to_id)
    if normalized is None or {x.get('versionId') for x in normalized} != set(ids):
        raise Rejected('评图须逐一对应送审版本')
    out=[]
    for x in normalized:
        defect=x.get('defect')
        if x.get('verdict') not in ('usable','blocked') or (x['verdict']=='blocked' and not (isinstance(defect,str) and defect.strip())):
            raise Rejected('明显缺陷须说明具体影响')
        critical=[dict(type='usage',where='整图',text=defect)] if x['verdict']=='blocked' else []
        minor=[]
        for m in (x.get('minor') if isinstance(x.get('minor'),list) else []):
            if isinstance(m,dict) and isinstance(m.get('text'),str) and m['text'].strip():
                minor.append(dict(where=str(m.get('where') or '画面').strip() or '画面',text=m['text'].strip()))
            elif isinstance(m,str) and m.strip():
                minor.append(dict(where='画面',text=m.strip()))
        observation=x.get('observation').strip() if isinstance(x.get('observation'),str) else ''
        out.append(dict(versionId=x['versionId'],verdict=x['verdict'],critical=critical,minor=minor,props={},recommendRequired=False,
                        value='',fitness='',observation=observation,reason=defect if critical else '基础要求符合，无明显缺陷'))
    return out


def validate_assessments(value, ids, code_to_id=None):
    normalized = _normalize_assessed_items(value, ids, code_to_id)
    if normalized is None:
        raise Rejected('每张候选须有一条图片评估且版本编号须与候选逐一对应')
    seen=[]
    for item in normalized:
        seen.append(item.get('versionId'))
        if item.get('verdict') not in ('usable','limited','blocked'):raise Rejected('图片评估 verdict 无效')
        if any(not isinstance(item.get(k),str) or not item[k].strip() for k in ('value','fitness','observation','reason')):raise Rejected('图片评估须填写画面价值、用途、实际观察和结论')
        if type(item.get('recommendRequired')) is not bool:raise Rejected('recommendRequired 须为布尔值')
        for key in ('critical','minor'):
            issues=item.get(key)
            if not isinstance(issues,list):raise Rejected(key+' 须为数组')
            for issue in issues:
                if not isinstance(issue,dict) or any(not isinstance(issue.get(k),str) or not issue[k].strip() for k in ('where','text')):raise Rejected('图片问题须含位置和原文')
                if key=='critical' and issue.get('type') not in ('identity','anatomy','usage'):raise Rejected('critical.type 无效')
        if item['critical'] and item['verdict']!='blocked':raise Rejected('critical 非空时 verdict 必须为 blocked')
        props=item.get('props')
        if not isinstance(props,dict) or any(not re.fullmatch(r'[a-z][a-z0-9_-]*',k) or not isinstance(v,str) or not v.strip() for k,v in props.items()):raise Rejected('props 须使用有效道具 ID 和可见状态')
    if set(seen)!=set(ids) or len(set(seen))!=len(ids):raise Rejected('图片评估版本编号须与候选逐一对应')
    return normalized


class ImageAssessmentMixin:
    def image_assessments(self,episode_id,need_key=None):
        with connect(self.db_path) as db:
            self._episode_in(db,episode_id)
            need=row(db,'SELECT id FROM asset_need WHERE episode_id=? AND need_key=?',episode_id,need_key)['id'] if need_key else None
            rows=db.execute('SELECT * FROM image_assessment WHERE episode_id=? AND (? IS NULL OR need_id=?) ORDER BY created_at,rowid',(episode_id,need,need)).fetchall()
        latest={}
        for item in rows:latest[(item['need_id'],item['version_id'])]=dict(item,body=json.loads(item['body']))
        return list(latest.values())

    def _observation_use(self,db,eid,need_id,vid):
        card = db.execute("SELECT * FROM asset_need WHERE id=? AND episode_id=? AND removed=0 AND adopted_version_id=?",
                          (need_id,eid,vid)).fetchone()
        if not card:
            raise Conflict("原素材卡或采用图已变更，未登记过期观察")
        use = {k:card[k] for k in ('episode_id','id','need_key','revision','adopted_version_id','kind','title',
                                    'description','image_prompt','scene_ids','role_id','state_id')}
        use['designHash'] = next((s['designHash'] for s in self._role_states(db,eid) if s['needKey']==card['need_key']),None)
        return use

    def _verified_observation(self, db, manifest):
        spec=manifest['imageAssessment']
        vid,=spec['versionIds']
        current=self._observation_use(db,manifest['episodeId'],spec['needId'],vid)
        if spec.get('observationUse'):
            if current!=spec['observationUse']:
                raise Conflict('素材用途或角色状态已经改变，未登记过期观察')
        else:
            original=next((json.loads(self.store.read_blob(e['sha256'])).get('item')
                           for e in manifest['inputs'] if e['role']=='image_assess_context'),None)
            if (not original or original.get('sceneIds')!=json.loads(current['scene_ids']) or
                    any(original.get(k)!=current[k] for k in ('title','kind','description','image_prompt','role_id','state_id'))):
                raise Conflict('旧观察与当前素材用途不符')
        return current

    def prepare_image_assess(self,episode_id,version_ids,command_id,need_key=None,context=None,episode_review=False,*,expert07=False):
        if not isinstance(version_ids,list) or not version_ids or (not episode_review and len(version_ids)>4) or len(set(version_ids))!=len(version_ids):raise Rejected('每次评估须有 1–4 张不同候选图')
        with transaction(self.db_path) as db:
            def create():
                board=(context or {}).get('boardShots')
                stage='plan' if board else 'asset_design'
                ep=self._episode_in(db,episode_id);art=row(db,'SELECT * FROM artifact WHERE episode_id=? AND stage=?',episode_id,stage)
                need=dict(row(db,'SELECT * FROM asset_need WHERE episode_id=? AND need_key=? AND removed=0',episode_id,need_key)) if need_key else None
                if need:
                    info={k:need.get(k) for k in ('title','kind','description','image_prompt','role_id','state_id')}
                    info['sceneIds']=json.loads(need['scene_ids'])
                else:info=dict(context or {})
                purposes=[]
                if episode_review:
                    purposes=[dict(r) for r in db.execute("SELECT id AS needId,title,kind,description,role_id AS roleId,state_id AS stateId,scene_ids AS sceneIds,adopted_version_id AS versionId FROM asset_need WHERE episode_id=? AND removed=0",(episode_id,)) if r['versionId'] in version_ids]
                    grid_uses=(context or {}).get('gridPurposes',[])
                    for use in grid_uses:
                        av=self.asset_version(use['versionId'],db)
                        if av['episode_id']!=episode_id or not av['grid']:raise Rejected('本段九宫格版本不符')
                        purposes.append(dict(needId=None,kind='grid',moment='对应段镜头过程',**use))
                    if {p['versionId'] for p in purposes}!=set(version_ids):
                        raise Rejected('整集检查的素材已变化')
                    choice_details={}
                    for r in db.execute("SELECT c.asset_version_id,c.shot_ids,d.details FROM image_choice c LEFT JOIN required_image_details d ON d.choice_id=c.id WHERE c.episode_id=?",(episode_id,)):
                        if r['asset_version_id'] in version_ids:
                            detail=json.loads(r['details']) if r['details'] else {}
                            choice_details[r['asset_version_id']]=dict(shotIds=json.loads(r['shot_ids'] or '[]'),depictsMoment=detail.get('depictsMoment') or detail.get('moment') or '')
                    for p in purposes:
                        cd=choice_details.get(p['versionId'],{})
                        if cd.get('depictsMoment') and not p.get('moment'):p['moment']=cd['depictsMoment']
                        if cd.get('shotIds') and not board:p['shotIds']=cd['shotIds']
                        if not p.get('moment'):
                            cat=CATEGORIES.get(p.get('kind'),p.get('kind'))
                            p['moment']='对应段镜头过程' if cat=='grid' else '开场基准/对应声明用途'
                    info={'purposes':purposes}
                contract=COARSE if episode_review else CONTRACT
                if board:
                    contract='08 只核对以下镜头和对应的格子。既定场景布局沿用参考，修订限于这些镜头。'+dumps(board)+COARSE_REPLY
                if episode_review and (context or {}).get("correction"):
                    contract+="\n前轮结果无法读取，请按本契约补交完整结果："+context["correction"]
                if not episode_review and (context or {}).get("formatRetry"):
                    contract+="\n前轮回包格式不合格（"+str(context["formatRetry"])+"）。请保留已有观察内容，只返回符合上述契约的 JSON 数组，不要用自然语言替代 JSON 数组。"
                    if (context or {}).get("previousReply"):
                        contract+="\n上一轮原回复：\n"+str(context["previousReply"])[:3000]
                if episode_review and (context or {}).get('visualReminder'):
                    contract += '\n请只指出所附原图上影响用途的明显穿帮。没有尺寸或看不清时记录观察限制，禁止把估算当成实测、要求核算尺寸或为证明关系补图。以下是原提醒：' + dumps(context['visualReminder'])
                observation_use=None
                if (context or {}).get("observationOnly"):
                    if episode_review or board or not need or len(version_ids)!=1:
                        raise Rejected("补观察须指定本集一张已采用图及对应的素材卡")
                    observation_use=self._observation_use(db,episode_id,need['id'],version_ids[0])
                    contract="打开所附采用图，按本卡用途记录可见细节、与基准的对照和用途限制。直接写观察正文。"
                visual_only = expert07 and not board
                if visual_only:
                    contract = contract.replace('微小文字和装饰差异','装饰差异') + '\n' + postimage.SCOPE
                from .shortcodes import build_map
                code_to_id, id_to_code = build_map(version_ids, prefix='I')
                if episode_review:
                    purpose_rows=[{k:v for k,v in dict(code=id_to_code[p['versionId']],versionId=p['versionId'],title=p['title'],kind=p.get('kind'),description=p.get('description',''),roleId=p.get('roleId'),stateId=p.get('stateId'),moment=p.get('moment'),shotIds=p.get('shotIds')).items() if v not in (None,'',[])} for p in purposes]
                    entries=[dict(role='request',name='基础用途',text=dumps(purpose_rows)),dict(role='request',name='整集一次评图',text=contract)]
                else:
                    script=self._adopted_content(db,episode_id,'script') or {}
                    scenes=[s for s in script.get('scenes',[]) if not info.get('sceneIds') or s.get('id') in info['sceneIds']]
                    entries=[dict(role='image_assess_context',name='条目用途与场次.json',text=dumps(dict(item=info,context=context or {},scenes=scenes))),dict(role='request',name='评估回包契约',text=contract)]
                from .requestimages import assessment_entry
                for vid in version_ids:
                    asset=self.asset_version(vid,db)
                    if asset['project_id']!=ep['project_id'] or asset['kind']!='image':raise Rejected('只能评估本项目候选图片')
                    entries.append(assessment_entry(self.store, asset, '候选-'+vid))
                if board:
                    for vid in board['sourceIds']:
                        asset=self.asset_version(vid,db)
                        entries.append(assessment_entry(self.store,asset,'当前镜头的既定参考-'+vid,'reference_image'))
                elif not observation_use and not (context or {}).get('visualReminder'):
                    orders = submitted_orders(self, db, episode_id, version_ids)
                    if orders:
                        entries.append(dict(role='request',name='本轮实投出图记录',
                            text='按图版对照实际出图词和有序参考图，素材卡只说明用途。未列出的图没有本集实投记录。'
                                 '仅评价候选成图，参考图不参与评选。仍按本次审核范围判断。\n'+dumps(orders)))
                        attached = set(version_ids)
                        for order in orders.values():
                            for ref in order["references"]:
                                if ref not in attached:
                                    entries.append(assessment_entry(self.store,self.asset_version(ref,db),
                                                                    '实投参考-'+ref,'reference_image'))
                                    attached.add(ref)
                from .materialcontext import material_context
                entries.append(dict(role='material_sources',name='图片来源与已确认用途.json',text=dumps(
                    material_context(db,episode_id,[dict(assetVersionId=v,shots=[],role='本批声明用途') for v in version_ids]))))
                accepted=[dict(r) for vid in version_ids for r in db.execute('SELECT * FROM accepted_image_issue WHERE asset_version_id=?',(vid,))]
                entries.append(dict(role='accepted_image_issue',name='用户已接受的问题清单.json',text=dumps(accepted)))
                matrix=self._cast_matrix(db,episode_id)
                role=info.get('role_id') or info.get('roleId')
                # 实测 136：有角色的条目只附该角色；没有角色的道具、空景、商品不附角色图。
                faceless=not role and CATEGORIES.get(info.get('kind'),info.get('kind')) in ('scene','prop','product')
                if episode_review:
                    review_roles={p.get('roleId') for p in purposes if p.get('roleId')}
                    has_grid=any(p.get('kind')=='grid' for p in purposes)
                    baselines={k:v for k,v in matrix['roster'].items() if v.get('assetVersionId') and v['assetVersionId'] not in version_ids and (has_grid or not review_roles or k in review_roles)}
                else:
                    baselines={} if faceless else {k:v for k,v in matrix['roster'].items() if (not role or k==role) and v.get('assetVersionId')}
                if board:
                    visible={role for shot in board['shots'] for role in shot.get('visibleRoles',[])}
                    baselines={k:v for k,v in baselines.items() if k in visible}
                entries.append(dict(role='role_baselines',name='固定角色外观与身份基准.json',text=dumps(baselines)))
                for key,baseline in baselines.items():
                    asset=self.asset_version(baseline['assetVersionId'],db)
                    entries.append(assessment_entry(self.store, asset, '角色对照-'+key, 'cast_baseline_image'))
                slot = self.episode_expert(episode_id)
                if episode_review:
                    selections={**self._kickoff(db,episode_id)['executor_plan'],**self._stage_executors(db,episode_id,stage)}
                    slot=self.active_selection(selections['review'], 'review')
                provider = slot['provider']
                if (context or {}).get('visualReminder'):
                    from .executors.base import supports_images
                    if not supports_images(self.executors[provider], slot.get('model')):
                        raise Rejected('素材提醒实图核验需要可看图的专家或独立评审')
                plan = dict(create=slot, review=slot)
                tid,_=self._draft_thread(db,ep['project_id'],episode_id,art['id'],stage,contract,plan)
                # Freeze the approved method even for a project whose earlier pack predates H.
                pack,profile=self._episode_method(db,episode_id)
                if not episode_review and not method_entries(pack,'image_assess',profile):
                    entries=method_entries(unifiedmethods.load(),'image_assess')+entries
                spec = dict(observationUse=observation_use,coarse=episode_review,observationOnly=bool((context or {}).get('observationOnly')),needId=need['id'] if need else None,versionIds=version_ids,codeMap=code_to_id,purposes=purposes)
                if visual_only:
                    spec['noTextReview'] = True
                rid=self._queue_run(db,tid,'image_assess',None,contract,provider=provider,entries=entries,discussion_only=True,workspace_revision=art['revision'],extra_header=dict(**({'singleCorrection':True, 'correctionOf':context['correctionOf']} if (context or {}).get('correctionOf') else {}),imageAssessment=spec))
                return dict(runId=rid,taskId=tid)
            return self._command(db,command_id,'prepare_image_assess',[episode_id,version_ids,need_key,context],create)

    def finish_image_assess(self,run_id):
        with connect(self.db_path) as db:
            run=row(db,'SELECT * FROM run WHERE id=?',run_id)
            if run['purpose']!='image_assess' or run['status']!='succeeded':raise Rejected('看图评估运行尚未成功')
            manifest,_=self.store.load_manifest(run['manifest_relpath'])
        spec=manifest['imageAssessment']
        reply=json.loads((self.store.run_dir(run_id)/'result.json').read_text())['reply']
        if spec.get('observationOnly') and not spec.get('coarse') and len(spec['versionIds']) == 1:
            from .intake import observation
            reply=observation(reply)
        raw_reply=reply
        if isinstance(reply,str):
            stripped=reply.strip()
            if stripped.startswith(('```json\n','```\n')) and stripped.endswith('```'):
                reply=stripped.split('\n',1)[1][:-3].strip()
        try:
            from .intake import unique_pairs
            parsed=json.loads(reply,object_pairs_hook=unique_pairs)
        except ValueError as exc:
            # Pure observation for a single already-adopted image: only accept non-JSON plain text,
            # never structured or fenced JSON payloads (even malformed ones).
            raw_text = raw_reply.strip() if isinstance(raw_reply, str) else ''
            text = reply.strip() if isinstance(reply, str) else ''
            if (
                spec.get('observationOnly')
                and not spec.get('coarse')
                and len(spec.get('versionIds') or []) == 1
                and text
                and not raw_text.startswith('```')
                and not text.startswith(('[', '{'))
            ):
                vid = spec['versionIds'][0]
                values = [dict(versionId=vid,verdict='observation',observation=reply,
                               recordKind='observation',value='',fitness='',critical=[],minor=[],props={},
                               recommendRequired=False,reason='')]
            else:
                raise Rejected('图片评估 reply 须为 JSON 数组') from exc
        else:
            values=(coarse_results if spec.get("coarse") else validate_assessments)(parsed,spec["versionIds"],spec.get("codeMap"))
        if spec.get('noTextReview') and not spec.get('observationOnly'):
            grids = {p['versionId'] for p in spec.get('purposes',[]) if p.get('kind')=='grid'}
            values = [item if item['versionId'] in grids else postimage.assessment(item) for item in values]
        record_kind = 'observation' if spec.get('observationOnly') else 'independent_review' if spec.get('coarse') else None
        if record_kind:
            values = [dict(item, recordKind=record_kind) for item in values]
        with transaction(self.db_path) as db:
            if spec.get('observationOnly'):
                if spec.get('coarse') or len(spec['versionIds'])!=1 or not spec.get('needId'):
                    raise Rejected('补观察须对应具体素材卡及唯一图版')
                current=self._verified_observation(db,manifest)
                for item in values:
                    item.update(verdict='observation',recommendRequired=False)
            if not db.execute('SELECT 1 FROM image_assessment WHERE run_id=?',(run_id,)).fetchone():
                for item in values:
                    needs=[p['needId'] for p in spec.get('purposes',[]) if p['versionId']==item['versionId']] or [spec['needId']]
                    for need in needs:
                        use=next((p for p in spec.get('purposes',[]) if p.get('needId')==need and p['versionId']==item['versionId']),None)
                        if spec.get('observationOnly'):
                            use=current
                        saved=dict(item,assessedUse=use) if use else item
                        db.execute('INSERT INTO image_assessment VALUES(?,?,?,?,?,?,?,?)',(new_id(),manifest['episodeId'],need,item['versionId'],run_id,item['verdict'],dumps(saved),self.clock()))
        return values

    def _prior_image_assess_state(self, command_id, exclude_prefix=None):
        """Reuse an already-saved assessment from an earlier round, or recover the last raw reply from prior rounds."""
        with connect(self.db_path) as db:
            rows = db.execute(
                "SELECT command_id, result FROM command WHERE kind='prepare_image_assess' AND command_id LIKE ? ORDER BY created_at DESC, rowid DESC",
                (command_id + ":%",),
            ).fetchall()
            last_reply = None
            for item in rows:
                if not re.fullmatch(re.escape(command_id)+r'(?::r\d+)?:format:\d+', item['command_id']):
                    continue
                try:
                    rid = json.loads(item['result']).get('runId')
                except (ValueError, TypeError, AttributeError):
                    continue
                if not rid:
                    continue
                if db.execute('SELECT 1 FROM image_assessment WHERE run_id=? LIMIT 1', (rid,)).fetchone():
                    return rid, None
                if exclude_prefix and item['command_id'].startswith(exclude_prefix + ':'):
                    continue
                if last_reply is None:
                    r = db.execute('SELECT status FROM run WHERE id=?', (rid,)).fetchone()
                    if r and r['status'] == 'succeeded':
                        res_path = self.store.run_dir(rid) / 'result.json'
                        if res_path.is_file():
                            try:
                                text = json.loads(res_path.read_text()).get('reply')
                                if isinstance(text, str) and text.strip():
                                    last_reply = text.strip()
                            except (ValueError, OSError):
                                pass
            return None, last_reply

    def _existing_assess_run(self, cmd_id):
        with connect(self.db_path) as db:
            saved = db.execute(
                "SELECT result FROM command WHERE kind='prepare_image_assess' AND command_id=?",
                (cmd_id,),
            ).fetchone()
        if not saved:
            return None
        try:
            return json.loads(saved['result']).get('runId')
        except (ValueError, TypeError, AttributeError):
            return None

    def assess_images(self,episode_id,version_ids,command_id,need_key=None,context=None,continuous_id=None):
        round_prefix = command_id
        prior = []
        cursor = self._continuous_record(continuous_id)['cursor'] if continuous_id else {}
        if continuous_id:
            saved_rid, _ = self._prior_image_assess_state(command_id)
            if saved_rid:
                return self.finish_image_assess(saved_rid)
            # Older workers put a wake counter in the command. Recover that
            # exact batch, never start another one merely because it changed.
            with connect(self.db_path) as db:
                prior = db.execute("SELECT command_id FROM command WHERE kind='prepare_image_assess' "
                                   "AND substr(command_id,1,?)=? ORDER BY rowid DESC",
                                   (len(command_id)+1, command_id+':')).fetchall()
            for item in prior:
                if re.fullmatch(re.escape(command_id)+r'(?::r\d+)?:format:\d+', item[0]):
                    round_prefix = item[0].rsplit(':format:',1)[0]
                    break
        first = None
        # The initial pair is still bounded. Replay any extra authorized history
        # and allow at most one new call for the exact failed receipt below.
        retained = sum(item[0].startswith(round_prefix + ":format:") for item in prior)
        for attempt in range(max(2, retained + 1)):
            cmd_id = f'{round_prefix}:format:{attempt}'
            existing_rid = self._existing_assess_run(cmd_id)
            if existing_rid:
                rid = existing_rid
            else:
                from .continuous import PROGRESS, production_position
                expert07 = bool(continuous_id and production_position(cursor)<PROGRESS.index('plan'))
                job = self.prepare_image_assess(episode_id, version_ids, cmd_id, need_key, context, expert07=expert07)
                rid = job['runId']
            first = first or rid
            from .continuous_images import parallel_worker
            if continuous_id and parallel_worker():
                rid = self._continuous_run_direct(continuous_id, rid)
            elif continuous_id:
                self._continuous_execute(continuous_id, rid)
                rid = self._continuous_record(continuous_id)["cursor"]["runId"]
            else:
                with connect(self.db_path) as db:
                    st = row(db, 'SELECT status FROM run WHERE id=?', rid)['status']
                if st != 'succeeded':
                    self.execute_run(rid)
            try:
                return self.finish_image_assess(rid)
            except Rejected as exc:
                with connect(self.db_path) as db:
                    last_run = dict(row(db, 'SELECT * FROM run WHERE id=?', rid))
                if last_run['status'] != 'succeeded':
                    raise
                exhausted = attempt >= 1 or last_run['format_attempts']
                if exhausted and cursor.get('explicitResumeRun') == rid:
                    exhausted = False
                if exhausted and not self._existing_assess_run(f'{round_prefix}:format:{attempt+1}'):
                    if continuous_id and not parallel_worker():
                        self._continuous_problem(
                            continuous_id,
                            '图片评估格式重试后仍不合格：'+str(exc),
                            stage='assets',
                            allow_content_repair=False,
                        )
                    raise Rejected('图片评估格式重试后仍不合格：'+str(exc)) from exc
                prev_reply = None
                res_path = self.store.run_dir(rid) / 'result.json'
                if res_path.is_file():
                    try:
                        text = json.loads(res_path.read_text()).get('reply')
                        if isinstance(text, str) and text.strip():
                            prev_reply = text.strip()
                    except (ValueError, OSError):
                        pass
                context = dict(context or {}, correctionOf=first, formatRetry=str(exc), **({'previousReply': prev_reply} if prev_reply else {}))
