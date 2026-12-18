"""Continuous 07 orchestration; generated versions and batch receipts are retained."""
import json
import math
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from .db import connect,transaction,dumps,new_id
from .errors import Rejected,Conflict,row
from .worksheet import CATEGORIES, asset_product_code
from . import fixedimage, imagenotes, postimage, imageproof, imageorder
from .effectiveversions import grid_locked
from .progress_expert import ProgressExpert
from .storage import canonical, sha256_bytes
from .images import (INTERRUPTED_IMAGE, TRANSPORT_FAILURE, INVALID_GRID, GRID_REGION_GUIDE,
                     REGION_GUIDE, MARKUP_GUIDE, repair_regions)


local=threading.local()
_LOCKS={}
_LOCKS_GUARD=threading.Lock()


def cursor_lock(cid):
    """同一连续制作的游标读改写串行进行，并行条目不会互相覆盖。"""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(cid,threading.RLock())


def parallel_worker():
    return getattr(local,'parallel',False)


class MaterialWait(Exception):
    def __init__(self, reason, running=False, kind=None, provider=None, role=None, batchIds=(), resetsAt=None, selection=None):
        self.reason=reason; self.running=running
        self.kind=kind; self.provider=provider; self.role=role
        self.batchIds=list(batchIds); self.resetsAt=resetsAt; self.selection=selection or {}

    def waiting(self):
        return dict(reason=self.reason,running=self.running,kind=self.kind,provider=self.provider,
                    role=self.role,batchIds=self.batchIds,resetsAt=self.resetsAt,**self.selection)


def image_block(error):
    if 'insufficient_quota' in error or 'HTTP 429' in error:
        return 'quota'
    if any(token in error for token in ('本机Codex尚未登录', '未配置 OpenAI API Key', 'HTTP 401', 'HTTP 403')):
        return 'auth'
    return None


def generated_count(attempts):
    return sum(1 for x in attempts if not x.get('edit') and not x.get('interrupted') and x.get('blockedBy')!='auth')



def usable(assessment,accepted=False):
    return accepted or assessment and (assessment['verdict']=='usable' or assessment['verdict']=='limited' and not assessment['critical'])


def image_choice_decisions(answer, code_to_id=None, valid_ids=None):
    # Accept the unambiguous envelope without changing any expert decision.
    if isinstance(answer,dict) and set(answer)=={'decisions'}:
        answer = answer['decisions']
    if not isinstance(answer, dict) or not code_to_id:
        return answer
    from .shortcodes import resolve_id
    allowed = set(valid_ids) if valid_ids is not None else set(code_to_id.values())
    resolved = {}
    for raw_key, decision in answer.items():
        vid = resolve_id(raw_key, code_to_id, allowed) or raw_key
        if isinstance(decision, dict) and decision.get('action') == 'reuse' and decision.get('versionId'):
            target = resolve_id(decision.get('versionId'), code_to_id, allowed)
            if target:
                decision = dict(decision, versionId=target)
        resolved[vid] = decision
    return resolved


def validate_image_choices(answer,targets,candidates,grids,protected,code_to_id=None):
    answer=image_choice_decisions(answer, code_to_id=code_to_id, valid_ids=set(targets)|set(candidates))
    if not isinstance(answer,dict):return ['回复须为按本轮图版编号索引的决定对象']
    missing=set(targets)-set(answer); extra=set(answer)-set(targets)
    if missing or extra:
        return ['只对 targetVersionIds 中的图版逐一作决定；缺少编号：'+dumps(sorted(missing))+
                '；多余编号：'+dumps(sorted(extra))+'。candidates 中其余图版仅供 reuse 选择，不能作为本轮决定的键。']
    for vid,decision in answer.items():
        if not isinstance(decision,dict) or decision.get('action') not in ('use','repair','reuse') or not isinstance(decision.get('reason'),str) or not decision['reason'].strip():
            return ['请写明采用、修图或换用已有图及理由：'+vid]
        if decision['action']=='reuse' and (not isinstance(decision.get('versionId'),str) or decision['versionId'] not in candidates or decision['versionId']==vid):
            return ['换用时选择另一张实际候选的 versionId：'+vid]
        if decision['action']=='reuse' and (vid in grids or decision['versionId'] in grids):
            return ['本次换用针对独立素材；九宫格沿用本段采用或编辑流程，不能跨段换用']
        if decision['action']!='use' and vid in protected:
            return ['这张图由导演显式指定必用，当前处理须保留原件及限定用途：'+vid]
        if decision['action']=='repair' and vid not in grids and 'regions' in decision:
            try:
                repair_regions(decision['regions'])
            except ValueError as exc:
                return [str(exc)]
    return []


def board_repair_regions(choice, cells):
    by_cell = {f['cell']:f['shotId'] for f in cells}
    named = choice.get('shotIds')
    if 'regions' in choice:
        regions = repair_regions(choice['regions'], by_cell)
        actual = {by_cell[r['cell']] for r in regions}
        if named and (not isinstance(named, list) or not all(isinstance(s, str) for s in named)
                      or set(named) != actual):
            raise ValueError('标出的格子须与点名的镜头一致')
        return regions
    # Historical expert replies only identified shots.
    if not isinstance(named, list) or not named or any(s not in by_cell.values() for s in named):
        raise ValueError('修图须点名本次核对范围内的格子或镜头')
    return repair_regions([dict(cell=i) for i, shot in by_cell.items() if shot in named], by_cell)


class ContinuousImages(ProgressExpert):
    def _image_choice_material(self,eid,assessments):
        from .materialcontext import material_context
        from .imageassess import submitted_orders
        rows=self.asset_worksheet(eid)['rows']
        vids={a['versionId'] for a in assessments}
        relevant=[n for n in rows if n['adopted_version_id'] in vids or vids.intersection(n['candidates'])]
        vids.update(v for n in relevant for v in n['candidates'])
        with connect(self.db_path) as db:
            products=[dict(r) for r in db.execute('SELECT code,version_id FROM episode_product WHERE episode_id=?',(eid,))]
            if not any(n['kind'] in ('prop','product') for n in relevant):
                products=[p for p in products if p['version_id'] in vids]
            from .imagechoices import raw_requirements
            protected=[r['versionId'] for r in raw_requirements(db,eid) if r.get('selectedBy')=='user']
            vids.update(p['version_id'] for p in products)
            refs=material_context(db,eid,[dict(assetVersionId=v,shots=[],role='本批选图候选') for v in sorted(vids)])
            orders=submitted_orders(self,db,eid,dict.fromkeys(a['versionId'] for a in assessments))
        from .shortcodes import build_map
        ordered_vids = sorted(vids)
        code_to_id, id_to_code = build_map(ordered_vids, prefix="I")
        return dict(targetVersionIds=sorted({a['versionId'] for a in assessments}),
                    codeMap=code_to_id,
                    assessments=[dict(a, code=id_to_code.get(a['versionId'])) for a in assessments],
                    candidates=[dict(versionId=v, code=id_to_code.get(v), name=self.asset_version(v)['name']) for v in ordered_vids],
                    products=products,directorRequired=protected,references=refs,
                    **(dict(submittedOrders=orders) if orders else {}),
                    imageIds=list(dict.fromkeys(ordered_vids+[v for order in orders.values() for v in order['references']])))

    def _image_product_links(self, cid, eid, rows):
        """Resolve only this worksheet's ambiguous props, in recoverable small batches."""
        from .productoriginals import original_item, uploaded_originals
        with connect(self.db_path) as db:
            ep=self._episode_in(db,eid)
            _, catalog=self._project_resources(db,ep['project_id'],eid)
            saved={r['ref']:json.loads(r['detail']) for r in db.execute(
                "SELECT ref,detail FROM ai_decision WHERE episode_id=? AND kind='choose_image' AND json_extract(detail,'$.recordKind')='asset_product_link' AND reverted_at IS NULL ORDER BY rowid",(eid,))}
            registered=dict(db.execute('SELECT version_id,code FROM episode_product WHERE episode_id=?',(eid,)))
            designs={n['source_version_id']:json.loads(row(db,'SELECT content FROM version WHERE id=?',n['source_version_id'])['content']) for n in rows}
            uploads = uploaded_originals(db, eid)
        if not catalog['products'] and not uploads:return
        upload_ids = {v['versionId'] for v in uploads}
        codes={p['code'] for p in catalog['products']}
        pending=[]
        for n in rows:
            if n['kind'] not in ('prop','product'):continue
            item=next(a for a in designs[n['source_version_id']]['assets'] if a['id']==n['need_key'])
            if asset_product_code(item):continue
            if item.get('sourceVersionIds'):
                self._continuous_checkpoint(cid)
                selected = self.use_uploaded_product(eid, n['need_key'], item['sourceVersionIds'],
                    f'{cid}:explicit-originals:{n["need_key"]}:{n["source_version_id"]}')
                self._image_state(cid, n['need_key'], selected=selected['versionId'])
                continue
            if n['decision']=='text_only' and not original_item(item):continue
            old=saved.get(n['id'],{})
            if old.get('sourceVersionId')==n['source_version_id'] and old.get('sourceProtocol')==2:continue
            if n['adopted_version_id'] in registered:
                self._continuous_checkpoint(cid)
                self._continuous_log(cid,'assets','choose_image',n['id'],'沿用已经登记的商品原图关系',
                    dict(recordKind='asset_product_link',sourceVersionId=n['source_version_id'],sourceProtocol=2,productCode=registered[n['adopted_version_id']]))
                continue
            # This only routes an ambiguity to the expert; it never assigns a code.
            # Ordinary props with no catalog/source mention need no extra judgment.
            wording=' '.join(str(item.get(k) or '') for k in ('title','description','imagePrompt')).casefold()
            mentions=['商品','目录','productcode','catalog',*[p['name'].casefold() for p in catalog['products']]]
            if n['kind']!='product' and not original_item(item) and not any(term in wording for term in mentions):continue
            pending.append(n)
        for offset in range(0,len(pending),6):
            group=pending[offset:offset+6]; keys={n['need_key'] for n in group}
            originals = {n['need_key'] for n in group if original_item(next(a for a in designs[n['source_version_id']]['assets'] if a['id']==n['need_key']))}
            material=dict(items=[dict(key=n['need_key'],title=n['title'],description=n['description'],prompt=n['image_prompt'],
                                     requiresOriginal=n['need_key'] in originals) for n in group],
                          products=[dict(code=p['code'],name=p['name']) for p in catalog['products']],
                          uploadedOriginals=[dict(versionId=v['versionId'],name=v['name']) for v in uploads], imageIds=list(upload_ids))
            def valid(a):
                if not isinstance(a,dict) or set(a)!=keys:return ['逐条返回本批素材编号']
                for key,v in a.items():
                    if not isinstance(v,dict) or not isinstance(v.get('reason'),str) or not v['reason'].strip():return ['每项须写原图来源及处理依据']
                    if isinstance(v.get('productCode'),str) and v['productCode'] in codes:continue
                    ids=v.get('sourceVersionIds')
                    if v.get('decision')=='uploaded_original' and isinstance(ids,list) and ids and all(isinstance(vid,str) and vid in upload_ids for vid in ids):continue
                    if key not in originals and v.get('productCode') is None and v.get('decision') in ('generate','text_only'):continue
                    return ['商品必须选实际目录原图或 uploadedOriginals 中的原图编号；不能用生成或只用文字代替已提供商品原图']
                return []
            answer,_=self._continuous_bounded_json(cid,'素材商品关联',group[0]['source_version_id']+':'+str(offset)+':sources-v2',
                '核对本批素材的真实图片来源，同时查看目录与随附的本集上传原图，不能把不在目录误判为没有原图。'
                'reply {"素材编号":{"productCode":"目录编号或 null","decision":"uploaded_original/generate/text_only","sourceVersionIds":["实际上传原图编号"],"reason":"依据及处理办法"}}。'
                '已有上传商品原图必须选择 uploaded_original，sourceVersionIds 只取 uploadedOriginals，可保留同一商品多个视角。商品部件可引用同一张完整商品原图。'
                '目录商品填写真实 productCode 直接取目录原图；只有普通的可生成道具才选 generate；纯文字说明且无需商品外观时才选 text_only。'
                'requiresOriginal=true 的条目不能重新生成、改画或退化为纯文字。不得自行把上传的场景或角色图当成商品原图。',material,valid,stage='asset_design')
            for n in group:
                self._continuous_checkpoint(cid)
                self._continuous_log(cid,'assets','choose_image',n['id'],answer[n['need_key']]['reason'],
                                     dict(answer[n['need_key']],recordKind='asset_product_link',sourceVersionId=n['source_version_id'],sourceProtocol=2))
                if answer[n['need_key']].get('decision')=='uploaded_original':
                    selected=self.use_uploaded_product(eid,n['need_key'],answer[n['need_key']]['sourceVersionIds'],
                        f'{cid}:source-original:{n["id"]}:{n["source_version_id"]}')
                    self._image_state(cid,n['need_key'],selected=selected['versionId'])
                    continue
                if answer[n['need_key']].get('decision')=='text_only' and not answer[n['need_key']].get('productCode'):
                    current=self._need(eid,n['need_key'])
                    self.set_asset_need(eid,n['need_key'],current['revision'],'text_only',f'{cid}:unmapped-text:{n["id"]}:{n["source_version_id"]}',reason=answer[n['need_key']]['reason'])

    def _image_catalog_reuse(self,cid,need):
        eid=need['episode_id']; key=need['need_key']
        if need['kind'] not in ('prop','product') or need['decision']=='text_only':return False
        with connect(self.db_path) as db:
            uploaded = db.execute("SELECT code,source FROM episode_product WHERE episode_id=?",(eid,)).fetchall()
            bound = next((r['code'] for r in uploaded if json.loads(r['source'] or '{}').get('needKey')==key), None)
            design=json.loads(row(db,'SELECT content FROM version WHERE id=?',need['source_version_id'])['content'])
            code=bound or next((asset_product_code(a) for a in design['assets'] if a['id']==key),None)
            saved=db.execute("SELECT detail FROM ai_decision WHERE episode_id=? AND ref=? AND kind='choose_image' AND json_extract(detail,'$.recordKind')='asset_product_link' AND reverted_at IS NULL ORDER BY rowid DESC LIMIT 1",(eid,need['id'])).fetchone()
            if not code and saved:
                link=json.loads(saved[0])
                if link.get('sourceVersionId')==need['source_version_id']:code=link.get('productCode')
        if not code:return False
        self._continuous_checkpoint(cid)
        master=self.use_project_product(eid,code,f'{cid}:catalog:{code}')['versionId']
        if need['decision']!='reuse' or need['adopted_version_id']!=master:
            self.set_asset_need(eid,key,need['revision'],'reuse',f'{cid}:catalog-need:{key}:{need["revision"]}',product_code=code,reason='按已确认的商品身份复用目录原图',continuous_id=cid)
        self._image_state(cid,key,selected=master)
        return True

    def _image_ratio(self,eid):
        with connect(self.db_path) as db:return self._kickoff(db,eid)['spec']['aspectRatio']

    def _image_options(self,eid,selected):
        selected=selected or {}
        provider=selected.get('provider') or self.system_image_channel()['provider']
        if provider not in self.image_providers_map:
            from .errors import ExecutorUnavailable
            raise ExecutorUnavailable('所选图像通道未配置：'+str(provider))
        caps=self._image_capabilities(provider);models=caps.get('models') or []
        model=selected.get('model') or caps.get('defaultModel')
        if caps.get('requiresModel') and not model:
            raise Rejected('请在图像通道选择已启用的生图型号')
        if model and model not in models:
            from .errors import ExecutorUnavailable
            raise ExecutorUnavailable('所选图像型号未由当前通道提供：'+str(model))
        sizes=caps.get('sizes') or []
        size=selected.get('size')
        if size not in sizes:
            with connect(self.db_path) as db:ratio=self._kickoff(db,eid)['spec']['aspectRatio']
            a,b=(float(v) for v in ratio.split(':'));target=a/b
            def distance(size):
                try:w,h=(float(v) for v in size.split('x'));return abs(math.log(w/h/target))
                except (ValueError,ZeroDivisionError):return float('inf')
            size=min(sizes,key=distance) if sizes else None
        if not size:raise Rejected('图像通道没有可用尺寸')
        qualities=caps.get('quality') or ['auto']
        quality=selected.get('quality') if selected.get('quality') in qualities else next((q for q in ('auto','high') if q in qualities),qualities[0])
        return dict(provider=provider,model=model,size=size,quality=quality)

    def _image_state(self,cid,key,**changes):
        with cursor_lock(cid):
            cursor=self._continuous_record(cid)['cursor'];states=cursor.setdefault('images',{})
            state=states.setdefault(key,dict(attempts=[],batchIds=[],requestIds=[]))
            state.update(changes);self._continuous_update(cid,cursor=cursor)
            return state

    def _need(self,eid,key):
        return next(r for r in self.asset_worksheet(eid)['rows'] if r['need_key']==key)

    def _image_fixed_role(self,cid,need):
        """实测 122：项目已登记固定身份图的角色，直接采用登记原图，不再出图或等导演选图。"""
        if CATEGORIES.get(need['kind'],need['kind'])!='identity' or not need.get('role_id'):return False
        with connect(self.db_path) as db:pid=self._episode_in(db,need['episode_id'])['project_id']
        try:roles={r['id'] for r in self.project_role_assets(pid)['roles']}
        except Rejected:return False
        if need['role_id'] not in roles:return False
        eid=need['episode_id'];key=need['need_key']
        vid=self.use_fixed_role(eid,need['role_id'],f'{cid}:fixed-role:{key}')['versionId']
        with transaction(self.db_path) as db:
            db.execute('INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)',(need['id'],vid))
        need=self._need(eid,key)
        self.set_asset_need(eid,key,need['revision'],'reuse',f'{cid}:fixed-role-reuse:{key}:{vid}',version_id=vid,reason='复用项目固定身份图',continuous_id=cid)
        self._continuous_log(cid,'assets','choose_image',vid,'项目已登记固定身份图，直接采用',dict(needKey=key,role=need['role_id']))
        return True

    def _image_library_candidates(self,cid,need):
        eid=need['episode_id'];key=need['need_key'];state=self._image_state(cid,key)
        if state.get('pendingBatch'):
            return
        if state.get('libraryChecked'):
            if state.get('libraryVerified') or state.get('fixPrepared') or state.get('libraryEntries'):
                return
            with connect(self.db_path) as db:
                last = db.execute("SELECT json_extract(detail,'$.error') FROM ai_decision WHERE continuous_id=? "
                                  "AND ref=? AND kind='expert_judgment' AND json_extract(detail,'$.purpose')='library_pick' "
                                  "ORDER BY rowid DESC LIMIT 1",(cid,key)).fetchone()
            if not last or not last[0]:
                return
            self._image_state(cid,key,libraryChecked=False)
        with connect(self.db_path) as db:
            pid=self._episode_in(db,eid)['project_id']
            design=json.loads(row(db,'SELECT content FROM version WHERE id=?',need['source_version_id'])['content'])
        item=next(a for a in design['assets'] if a['id']==key)
        if (item.get('evidenceStatus')=='planned' and need['decision']=='generate'
                and need['image_prompt'].strip() and not item.get('libraryEntryId')):
            return
        category=CATEGORIES.get(need['kind'],need['kind'])
        candidates=[r for r in self.library(pid) if r['status'] in ('approved','limited') and r['category']==category and (category!='identity' or need['role_id'] in r.get('roles',[]))]
        # 实测 135：同类库图常有几十张且多与本条目无关（洗衣机条目拉来爆米花、洗车工具），逐张看图评估很费时。
        # 先按库图名称与用途说明挑出确实可能适用的，没有就直接出图。
        candidates=self._library_pick(cid,need,candidates)
        mapping={}
        with transaction(self.db_path) as db:
            for item in candidates:
                copied=self._copy_library_image(db,item['id'],eid)['versionId']
                db.execute('INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)',(need['id'],copied));mapping[copied]=item['id']
        self._image_state(cid,key,libraryChecked=True,libraryVerified=True,libraryEntries=mapping)

    def _reviewed_image_prompt(self,cid,eid,key,source,feedback,method,*,unchanged_reason=None):
        """Ask the writer to implement the existing image repair decision."""
        from .imageassess import image_prompt_body
        original = source
        # Recover the artwork brief from earlier worksheet versions which saved
        # the review envelope alongside the actual prompt.
        source=source.split('\n上一轮实际评估，修正指出的问题：',1)[0]
        if '。原画面要求：' in source and '按原用途修正明显缺陷：' in source:
            source=source.split('。原画面要求：',1)[1]
        if not feedback:return source
        materials=dict(asset=key,source=source,review=feedback,method=method)
        instruction=('把评估中需要改变的内容落实成这张图片最终可见的状态，保留原稿的角色、构图和其他既定要求。'
                     'reply 为 JSON 对象，仅含 prompt 字符串，内写完整生图正文，沿用原稿语言，不加标题、修改说明或评估理由。')
        stage='plan' if key.startswith('grid:') else 'asset_design'
        fixed=None
        protected=[]
        if stage=='asset_design' and imageproof.active(self,cid):
            with connect(self.db_path) as db:
                fixed=fixedimage.for_need(self,db,eid,key,source)
                if not fixed:
                    protected=imageproof.role_passages(self,db,eid,source)
        if method=='局部修图':
            instruction=('为第一张底图写局部编辑指令，原稿只用于核对既定要求。用原稿语言直接描述错误位置、'
                         '要去除或更正的内容、修好后的可见状态、遮挡处应补回的背景和必须保留的细节。'
                         '只处理本轮点名的问题，不重述整张图或其他格，不重排构图、改变身份或添加动作。'
                         + ('' if fixed else '保留要求逐字引用的角色原文。')
                         + 'reply 只返回含 prompt 字符串的 JSON 对象。')
        if fixed:
            materials['source']=fixedimage.changes(source,fixed)
            materials['fixedRole']=fixed['id']
            instruction+=' 固定角色严格遵守身份原图，不复述原有外观。开头只另列本次变化及适用范围，随后只写画面事件。工作台保留完整固定原文和指定服装字样。'
        if protected:
            materials['protectedRoleText']=protected
            instruction+=' protectedRoleText 是已有角色原文，必须在正文中逐字保留，不删减、不改写。'

        def read_body(reply, run_id):
            body = image_prompt_body(reply)
            imageproof.check_passages(protected, body)
            if unchanged_reason and body.strip() == original.strip():
                # A parseable but unchanged revision belongs to the writer. Keep
                # the expert's original decision if only the writer is replaced.
                raise imageproof.Unapproved(f'素材「{key}」的生图正文未修改：{unchanged_reason}', run_id)
            return body

        art=self._continuous_art(eid,stage)
        digest=sha256_bytes(canonical(materials))
        job=imageproof.prompt_task(self,eid,stage,instruction,cid=cid,discussion_only=True,
            workspace_revision=art['revision'],creation_role='create',
            bounded_judgment=dict(kind='image_prompt_revision',materials=materials),
            command_id=f'{cid}:image-prompt:{digest}')
        actual=imageproof.execute_prompt(self,cid,job['runId'],stage=stage)
        reply=json.loads((self.store.run_dir(actual)/'result.json').read_text())['reply']
        try:
            return read_body(reply, actual)
        except ValueError as exc:
            with connect(self.db_path) as db:
                if db.execute('SELECT format_attempts FROM run WHERE id=?',(actual,)).fetchone()[0]:
                    if stage == 'asset_design':
                        raise imageproof.Unapproved(str(exc), actual) from exc
                    raise Rejected(str(exc)) from exc
            # Older services could accept an empty prompt. Preserve that reply and
            # the original scope in one linked correction using the same writer role.
            correction=dict(materials, sourceRunId=actual, previousReply=reply, formatErrors=[str(exc)])
            job=imageproof.prompt_task(self,eid,stage,instruction+'\n前次回复未通过收稿检查。按材料中的具体错误补齐本张图的 prompt。',
                cid=cid,discussion_only=True,workspace_revision=art['revision'],creation_role='create',
                correction_of=actual, bounded_judgment=dict(kind='image_prompt_revision',materials=correction),
                command_id=f'{cid}:image-prompt-correction:{actual}')
        actual=imageproof.execute_prompt(self,cid,job['runId'],stage=stage)
        reply=json.loads((self.store.run_dir(actual)/'result.json').read_text())['reply']
        try:
            return read_body(reply, actual)
        except ValueError as exc:
            if stage == 'asset_design':
                raise imageproof.Unapproved(str(exc), actual) from exc
            raise Rejected(str(exc)) from exc

    def _image_generate(self,cid,need,edit=None):
        eid,key=need['episode_id'],need['need_key']
        self._continuous_checkpoint(cid)
        try:
            return self._generate_reviewed_image(cid,need,edit)
        except imageorder.StaleProof as stale:
            # Only an unsent order may be retired. Keep its batch and request receipts.
            state=self._image_state(cid,key)
            pending=state.get('pendingBatch')
            attempts=state['attempts']
            if pending:
                if pending != stale.current['batchId']:
                    raise
                imageorder.retire(self,pending,key)
                if any(r['state']!='cancelled' for r in self.batch_view(pending)['requests'] if not r.get('replaced')):
                    raise
                attempts=attempts[:-1]
            current=self._need(eid,key)
            self._image_state(cid,key,pendingBatch=None,attempts=attempts,epoch=new_id())
            self._continuous_checkpoint(cid)
            if current['adopted_version_id'] or current['decision']=='reuse':
                return current
            return self._generate_reviewed_image(cid,current,edit if current['image_prompt']==need['image_prompt'] else None)

    def _generate_reviewed_image(self,cid,need,edit=None):
        eid=need['episode_id'];key=need['need_key'];state=self._image_state(cid,key)
        # A saved batch receipt takes precedence over preparing another request.
        unfinished=state.get('pendingBatch')
        if unfinished:
            batch=self.batch_view(unfinished)
            if batch['state']=='cancelled' and any(
                    r['state']=='cancelled' and not r.get('replaced') and r.get('error')=='未派发，等待核对当前出图全文'
                    for r in batch['requests']):
                raise imageorder.StaleProof(key,unfinished)
            if batch['state'] in ('failed','partially_succeeded','cancelled'):
                requests=[r for r in batch['requests'] if not r.get('replaced')]
                if not any(r['state']=='succeeded' for r in requests):
                    attempts=state['attempts'];attempt=attempts[-1]
                    errors=[r.get('error') or r['state'] for r in requests]
                    interrupted=bool(errors) and all(e in (INTERRUPTED_IMAGE, TRANSPORT_FAILURE) for e in errors)
                    blocked=next((kind for e in errors if (kind := image_block(e))), None)
                    attempt['result']='被打断，未出图' if interrupted else '出图失败：'+'；'.join(dict.fromkeys(errors))
                    if interrupted:attempt['interrupted']=True
                    if blocked:attempt['blockedBy']=blocked
                    changes=dict(pendingBatch=None,attempts=attempts)
                    if interrupted:changes['interruptionRetries']=state.get('interruptionRetries',0)+1
                    if interrupted and attempt.get('edit'):changes['edits']=max(0,state.get('edits',0)-1)
                    self._image_state(cid,key,**changes)
                    if blocked:
                        failed_request=next(r for r in requests if image_block(r.get('error') or '')==blocked)
                        provider='codex' if blocked=='auth' and failed_request['provider']=='codex-native' else failed_request['provider']
                        raise MaterialWait('；'.join(dict.fromkeys(errors)),kind=blocked,provider=provider,role='image',
                                           batchIds=[batch['id']],selection=dict(model=failed_request['model']))
                    if interrupted and not attempt.get('edit'):
                        self._continuous_log(cid,'assets','regenerate_image',batch['id'],'上一张被打断未出图，按当前通道重出',dict(needKey=key))
                    return self._need(eid,key)
        else:
            n=len(state['attempts'])+1   # 命令号含局部修图次数，保证不与旧批次重复
            generated=generated_count(state['attempts'])+1
            local_repair=state.get('localImageRepair') or {}
            if (not edit and local_repair.get('markupRegions')
                    and local_repair['token']==state.get('epoch')
                    and local_repair['previous'] in need['candidates']
                    and (local_repair['prompt']==need['image_prompt']
                         or need.get('base_version_id')==local_repair['previous'])):
                edit=dict(versionId=local_repair['previous'],regions=local_repair['markupRegions'],
                          prompt=need['image_prompt'] if need.get('base_version_id')==local_repair['previous']
                                 else '只修第一张底图，其他输入仅作参考。'+MARKUP_GUIDE+local_repair['prompt'],
                          instruction=local_repair['judgment']['reason'])
            prior=self.image_assessments(eid,key)
            evidence=[r['body'] for r in prior]
            prompt=need['image_prompt']
            if state.get('basePrompt') and not imageproof.active(self,cid):
                prompt=state['basePrompt']
            if not str(prompt or '').strip():
                # 实测 122：说清是哪一项、为什么不能出图、导演怎么处理，而不是只给“请填写出图提示词”。
                raise MaterialWait(f'素材「{need["title"]}」缺少出图提示词')
            if edit:
                method='局部修图'
                prompt=edit['prompt']
            else:
                method='首次生成' if generated==1 else '常规重出' if generated==2 else '简化同时出现的角色与动作'
                if generated>=2:
                    prompt=self._reviewed_image_prompt(cid,eid,key,prompt,evidence,method)
            proof=imageproof.ensure(self,cid,need,prompt)
            if proof:
                prompt=proof['raw']
                self._continuous_checkpoint(cid)
            command=f'{cid}:{"edit" if edit else "generate"}:{key}:{state.get("epoch",0)}:{n}'
            base=edit['versionId'] if edit else None
            revision=need['revision']
            # set_asset_need and batch preparation commit separately. Replay the
            # exact saved command if its only change was the revision increment.
            # Any later edit still fails the normal command-content check.
            previous=[eid,key,revision-1,'generate',prompt,'',None,base]
            with connect(self.db_path) as db:
                saved=db.execute('SELECT kind,payload_hash FROM command WHERE command_id=?',(command,)).fetchone()
            if (saved and saved['kind']=='set_asset_need'
                    and saved['payload_hash']==sha256_bytes(canonical(previous))):
                revision-=1
            self.set_asset_need(eid,key,revision,'generate',command,prompt=prompt,version_id=base,continuous_id=cid)
            need=self._need(eid,key)
            with connect(self.db_path) as db:
                design=json.loads(row(db,'SELECT content FROM version WHERE id=?',need['source_version_id'])['content'])
            product=next((asset_product_code(item) for item in design['assets'] if item['id']==key),None)
            if product:self.use_project_product(eid,product,f'{cid}:product:{product}')
            options=self._image_options(eid,self._image_channel(cid,eid))
            if proof:
                options['prompt_proofs']={key:proof}
            if edit and edit.get('regions'):
                options['markup_regions']=edit['regions']
            created=self.prepare_asset_batch(eid,{key:need['revision']},command_id=f'{cid}:batch:{key}:{state.get("epoch",0)}:{n}',**options)
            batch=self.batch_view(created['batchId'])
            attempts=[*state['attempts'],dict(n=n,method=method,result='待回执',**({'edit':True,'base':edit['versionId']} if edit else {}))]
            self._image_state(cid,key,pendingBatch=batch['id'],needRevision=need['revision'],attempts=attempts,batchIds=[*state['batchIds'],batch['id']],requestIds=[*state['requestIds'],*[r['id'] for r in batch['requests']]])
            if n>1:self._continuous_log(cid,'assets','regenerate_image',batch['id'],method,dict(needKey=key,attempt=n,**({'edit':edit['instruction'],'base':edit['versionId']} if edit else {})))
        self._continuous_checkpoint(cid)
        if not batch['authorization']:
            self.authorize_batches(eid,{batch['id']:batch['summary_hash']},f'{cid}:authorize:{batch["id"]}')
            batch=self.batch_view(batch['id'])
        if batch['state'] in ('authorized','partial'):self.execute_batch(batch['id'])
        batch=self.batch_view(batch['id'])
        if batch['state']!='completed' and not (batch['state']=='partially_succeeded' and any(r['state']=='succeeded' and not r.get('replaced') for r in batch['requests'])):
            with connect(self.db_path) as db:
                running=bool(db.execute("SELECT 1 FROM image_request WHERE batch_id=? AND state='submitted'",(batch['id'],)).fetchone())
            if batch['state'] in ('failed','partially_succeeded','cancelled'):
                return self._image_generate(cid,self._need(eid,key))
            lost = any(r['state'] == 'unknown' and not r.get('replaced')
                       and (retryable := getattr(self.image_providers_map.get(r['provider']), 'cannot_retrieve', None))
                       and retryable(r['local_request_id'])
                       for r in batch['requests'])
            reason = '原请求已结束且无图，复查后自动补发（最多 2 次）' if lost else '等待原图片请求返回'
            raise MaterialWait(reason,running=running,
                               kind='image_wait',role='image',batchIds=[batch['id']])
        current=self._need(eid,key);state=self._image_state(cid,key)
        attempts=state['attempts'];attempts[-1]['result']='候选已保存'
        self._image_state(cid,key,pendingBatch=None,attempts=attempts,interruptionRetries=0)
        self._continuous_checkpoint(cid)
        if current['revision']!=state['needRevision']+1:
            self._image_state(cid,key,assessedRevision=None)
            self._continuous_log(cid,'assets','apply_user_change',key,'条目提交后已修改，结果仅保存为候选，按当前用途重新评估',dict(submittedRevision=state['needRevision'],currentRevision=current['revision']))
        return current

    def _image_choose(self,cid,need,assessment,user=False,accept=False):
        eid=need['episode_id'];key=need['need_key'];vid=assessment['versionId']
        if accept and not user:raise Rejected('只有用户可以接受图片严重问题')
        state=self._image_state(cid,key);entry=state.get('libraryEntries',{}).get(vid)
        if entry:
            self.set_asset_need(eid,key,need['revision'],'reuse',(f'{cid}:user-reuse:{key}:{vid}:{need["revision"]}' if user else f'{cid}:reuse:{key}:{vid}'),entry_id=entry,reason=assessment['reason'],continuous_id=None if user else cid)
        elif need['adopted_version_id']!=vid or user:
            command = f'{cid}:user-adopt:{key}:{vid}:{need["revision"]}' if user else f'{cid}:image-adopt:{key}:{vid}'
            self.adopt_asset_needs(eid,{key:dict(versionId=vid,revision=need['revision'])},command,
                                   continuous_id=None if user else cid)
        detail=dict(assessment=assessment,needKey=key)
        if accept:detail['userDirection']=dict(stage='closing_manual_revision',instruction='用这张，保留这个问题',critical=assessment['critical'])
        decision=self._continuous_log(cid,'assets','choose_image',vid,assessment['reason'],detail)
        if accept:
            with transaction(self.db_path) as db:
                for issue in assessment['critical']:
                    db.execute('INSERT OR IGNORE INTO accepted_image_issue VALUES(?,?,?,?,?)',(vid,issue['type']+':'+issue['where'],issue['text'],decision,self.clock()))
        if assessment['recommendRequired']:
            self.mark_image(eid,vid,'required',command_id=f'{cid}:required:{vid}',requirement=dict(reason=assessment['reason'],fitness='limited' if assessment['minor'] or assessment['critical'] else 'pass',limitations='；'.join(i['text'] for i in [*assessment['critical'],*assessment['minor']])))
            with transaction(self.db_path) as db:
                record=row(db,"SELECT d.* FROM required_image_details d JOIN image_choice c ON c.id=d.choice_id WHERE c.episode_id=? AND c.asset_version_id=? AND c.mark='required'",eid,vid)
                body=json.loads(record['details']);body['selectedBy']='user' if user else 'agent'
                db.execute('UPDATE required_image_details SET details=? WHERE choice_id=?',(dumps(body),record['choice_id']))
        with connect(self.db_path) as db:design=json.loads(row(db,'SELECT content FROM version WHERE id=?',need['source_version_id'])['content'])
        product=next((asset_product_code(item) for item in design['assets'] if item['id']==key),None)
        if product:self.use_project_product(eid,product,f'{cid}:product:{product}')
        self._image_state(cid,key,selected=vid)

    def system_image_channel(self):
        saved = self.get_setting('default-image-channel')
        provider = saved.get('provider') if isinstance(saved, dict) else saved
        if not provider:
            channels = self.image_providers()
            api = 'openai-image-api'
            provider = api if channels.get(api, {}).get('settings', {}).get('keyConfigured') else next(iter(channels), None)
        caps = self._image_capabilities(provider) if provider in self.image_providers_map else {}
        return dict(provider=provider, model=caps.get('defaultModel'))

    def save_system_image_channel(self, provider, model=None):
        if provider not in self.image_providers_map:
            raise Rejected('未配置的图像通道：'+str(provider))
        caps = self._image_capabilities(provider)
        if model is None:
            model = caps['defaultModel']
        if (model or caps.get("requiresModel")) and model not in (caps.get("models") or []):
            raise Rejected('请先在「我的模型服务」启用该通道支持的生图型号')
        selection = dict(provider=provider, model=model)
        self.put_setting('default-image-channel', selection)
        return selection

    def episode_image_channel(self,episode_id,options=None):
        """本集指定优先；未指定时，每次读取当前系统默认设置。"""
        if options is None:
            with connect(self.db_path) as db:
                run = db.execute("SELECT json_extract(cursor,'$.imageOptions') FROM continuous_run "
                                 "WHERE episode_id=? ORDER BY created_at DESC LIMIT 1", (episode_id,)).fetchone()
            options = json.loads(run[0]) if run and run[0] else {}
        saved=self.get_setting('image-channel:'+episode_id)
        if saved and saved.get('provider'):
            return {**options,'provider':saved['provider'],'model':saved.get('model'),'source':'director'}
        if options.get('provider'):return {**options,'source':'kickoff'}
        return {**options,**self.system_image_channel(),'source':'default'}

    def save_episode_image_channel(self,episode_id,provider,model=None,command_id=None):
        """导演一改就保存；连续制作下一次出图起按新的通道与型号。"""
        channels=self.image_providers()
        if provider not in channels:
            from .errors import ExecutorUnavailable
            raise ExecutorUnavailable('所选图像通道未配置：'+str(provider))
        models=channels[provider]['capabilities'].get('models') or []
        if (models or model or channels[provider]['capabilities'].get('requiresModel')) and model not in models:raise Rejected('所选图像型号不可用')
        with connect(self.db_path) as db:self._episode_in(db,episode_id)
        self.put_setting('image-channel:'+episode_id,dict(provider=provider,model=model if models else None))
        return self.episode_image_channel(episode_id)

    def _image_channel(self,cid,eid):
        return self.episode_image_channel(eid,self._continuous_record(cid)['cursor'].get('imageOptions'))

    def _replacement_image_batch(self, cid, eid, batch, request):
        """Keep the original batch receipt, reroute only an explicitly failed item."""
        error = request.get('error') or ''
        if request['state'] == 'failed' and error.startswith(INVALID_GRID):
            from .continuous import Halt
            self._continuous_update(cid, state='failed', reason=error)
            raise Halt()
        command = f"{cid}:image-replacement:{request['id']}"
        with connect(self.db_path) as db:
            saved = db.execute("SELECT result FROM command WHERE command_id=?", (command,)).fetchone()
        if saved:
            return json.loads(saved[0])["batchId"]
        if request['state'] not in ('failed', 'confirmed_not_executed'):
            return None
        selected = self._image_channel(cid, eid)
        options = self._image_options(eid, selected)
        if (options['provider'], options['model']) == (request['provider'], request['model']):
            return None
        self.resubmit_request(request['id'], f"{cid}:retry-current-channel:{request['id']}")
        return batch['id']

    def _image_parallelism(self,cid):
        eid=self._continuous_record(cid)['episode_id']
        try:provider=self._image_options(eid,self._image_channel(cid,eid))['provider']
        except Rejected:return 1
        channel=getattr(self,'image_providers_map',{}).get(provider)
        return max(1,int(getattr(channel,'max_concurrency',1) or 1))

    def _available_image_candidates(self, need, retired):
        candidates = [vid for vid in need['candidates'] if vid not in retired]
        if not candidates or not need['depends_on']:
            return candidates
        # A historical candidate can survive a dependency change on the worksheet.
        # Compare the actual frozen input images before automatically reusing it.
        with connect(self.db_path) as db:
            current_inputs = {
                r[0] for r in db.execute(
                    "SELECT v.sha256 FROM asset_need n JOIN asset_version v ON v.id=n.adopted_version_id "
                    "WHERE n.episode_id=? AND n.removed=0 AND n.need_key IN (SELECT value FROM json_each(?))",
                    (need['episode_id'], dumps(need['depends_on'])),
                )
            }
            generated = db.execute(
                "SELECT r.*, b.spec FROM asset_need_request n JOIN image_request r ON r.id=n.request_id "
                "JOIN image_batch b ON b.id=r.batch_id WHERE n.need_id=? AND r.state='succeeded' "
                "AND r.asset_version_id IN (SELECT value FROM json_each(?))",
                (need['id'], dumps(candidates)),
            ).fetchall()
        stale = set()
        for request in generated:
            inputs = json.loads(request['spec']).get('inputs') or []
            ordinal = self._original_ordinal(request)
            if ordinal <= len(inputs) and not current_inputs.issubset(inputs[ordinal - 1]):
                stale.add(request['asset_version_id'])
        return [vid for vid in candidates if vid not in stale]

    def _image_need_round(self,cid,need,parallel=False):
        """一个条目的一轮：复用固定角色或库图，评估现有候选，不合格就出图再评，直到可用或需要停下。返回等待原因或 None。"""
        local.parallel=parallel
        eid=need['episode_id'];key=need['need_key']
        previous=self._continuous_record(cid)['cursor']
        prior_blocks=previous.get('blocks',[])
        prior_counts=previous.get('wakeCounts',{})
        try:
            self._continuous_checkpoint(cid)
            from .effectiveversions import image_choice
            with connect(self.db_path) as db:
                locked = image_choice(self, db, eid, key)
            if locked:
                if need['adopted_version_id'] != locked:
                    self.adopt_asset_needs(eid, {key:dict(versionId=locked,revision=need['revision'])},
                                           f'{cid}:image-limit:{key}:{locked}', continuous_id=cid)
                return None
            parked=self._image_state(cid,key).get('parkedQueue',[])
            if parked:
                if parallel:
                    for rid in parked:self._continuous_run_direct(cid,rid)
                else:
                    self._continuous_cursor(cid,queue=parked)
                    self._continuous_execute(cid)
                self._image_state(cid,key,parkedQueue=[],executionFailure=None)
            if self._image_catalog_reuse(cid,need):return None
            if need['adopted_version_id'] and not need['generation_requested']:return None
            if self._image_fixed_role(cid,need):return None
            if not need['candidates']:
                self._image_library_candidates(cid,need)
            need=self._need(eid,key)
            state=self._image_state(cid,key)
            retired=set(state.get('retiredCandidates',[]))
            if state.get('pendingBatch') or not self._available_image_candidates(need,retired):
                self._image_generate(cid,need)
            self._continuous_checkpoint(cid)
            need=self._need(eid,key)
            if need['adopted_version_id'] and not need['generation_requested']:return None
            available=self._available_image_candidates(need,retired)
            if not available:
                raise MaterialWait('出图未取得文件，可重试',kind='transient',role='image')
            vid=available[-1]
            entry=state.get('libraryEntries',{}).get(vid)
            if not entry:
                self._expert_rule_result(cid, 'assets', key, vid, '07 素材图 ' + need['title'], material_need=True)
            revision=need['revision']
            if entry:self.set_asset_need(eid,key,revision,'reuse',f'{cid}:ready-library:{key}:{vid}:{revision}',entry_id=entry,reason='按条目用途复用已选库图')
            else:self.adopt_asset_needs(eid,{key:dict(versionId=vid,revision=revision)},f'{cid}:ready:{key}:{vid}:{revision}',continuous_id=cid)
            self._continuous_log(cid,'assets','choose_image',vid,'为分镜选用已有图片版本',dict(needKey=key,reused=bool(entry)))
            self._image_state(cid,key,selected=vid)
            return None
        except MaterialWait as exc:
            with cursor_lock(cid):
                queued=self._continuous_record(cid)['cursor'].get('queue',[]) if not parallel else []
                if queued:
                    self._image_state(cid,key,parkedQueue=queued)
                    self._continuous_cursor(cid,queue=[])
            return exc.waiting()
        except imageproof.Unapproved as exc:
            return dict(reason=str(exc), running=False, promptRun=exc.run_id)
        except Rejected as exc:
            # Keep the real error. Independent assets can still complete.
            return dict(reason=str(exc),running=False)
        except Exception as exc:
            from .continuous import Halt
            value=self._continuous_record(cid)
            if parallel or not isinstance(exc,Halt) or value['state']!='waiting_external' or value['pause_requested']:raise
            self._image_state(cid,key,parkedQueue=value['cursor'].get('queue',[]),executionFailure=value['reason'])
            self._continuous_cursor(cid,queue=[])
            self._continuous_update(cid,state='running',reason=None)
            blocks=value['cursor'].get('blocks',[])
            fields={k:blocks[0].get(k) for k in ('kind','provider','role','batchIds','resetsAt','model','effort') if k in blocks[0]} if blocks else {}
            with cursor_lock(cid):
                cursor=self._continuous_record(cid)['cursor'];cursor.update(blocks=prior_blocks,wakeCounts=prior_counts);cursor.pop('pendingBlocks',None)
                self._continuous_update(cid,cursor=cursor)
            return dict(reason=value['reason'],running=False,**fields)
        finally:
            local.parallel=False

    def _continuous_run_direct(self,cid,rid):
        """并行时每个条目自己执行评估运行，不经过共享运行队列；失败只影响本条目。"""
        retried=False;original_rid=rid
        rid=self._continuous_record(cid)['cursor'].get('directRuns',{}).get(rid,rid)
        while True:
            with cursor_lock(cid):
                cursor=self._continuous_record(cid)['cursor']
                cursor.setdefault('directRuns',{})[original_rid]=rid
                if rid not in cursor['ownedRuns']:
                    cursor['ownedRuns'].append(rid)
                self._continuous_update(cid,cursor=cursor)
            value=self._continuous_checkpoint(cid)
            rid=value['cursor'].get('directRuns',{}).get(original_rid,rid)
            with connect(self.db_path) as db:run=dict(row(db,'SELECT * FROM run WHERE id=?',rid))
            was_queued=run['status']=='queued'
            if was_queued:
                for follow in self.execute_run(rid) or []:self.execute_run(follow)
                with connect(self.db_path) as db:run=dict(row(db,'SELECT * FROM run WHERE id=?',rid))
            if run['status']=='succeeded':return rid
            if run['status']=='waiting_quota' and (was_queued or retried):
                from .continuous_recovery import parse_resets
                raise MaterialWait('执行器额度用完，等待自动恢复',kind='quota',provider=run['provider'],role='image_assess',resetsAt=parse_resets(run),
                                   selection=dict(model=run['requested_model'],effort=run['requested_effort']))
            if run['status'] in ('running','preparing'):raise MaterialWait('正在评估图片',running=True)
            restart=self._restart_retry(cid,run)
            if restart:
                rid=restart
                with cursor_lock(cid):
                    cursor=self._continuous_record(cid)['cursor']
                    cursor.setdefault('directRuns',{})[original_rid]=rid
                    self._continuous_update(cid,cursor=cursor)
                continue
            if run['status'] == 'failed' and run['reason'] in ('schema', '回包两次不符合契约'):
                header, _ = self.store.load_manifest(run['manifest_relpath'])
                if run['format_attempts'] or header.get('singleCorrection'):
                    raise Rejected(run.get('diagnostic') or '图片评估已补正一次')
            if run['status'] in ('failed','stopped','waiting_quota') and not retried:
                rid=self.retry_run(rid,command_id=f'{cid}:retry:{rid}',**self._continuous_retry_slot(cid,run))['runId'];retried=True
                with cursor_lock(cid):
                    cursor=self._continuous_record(cid)['cursor']
                    cursor.setdefault('directRuns',{})[original_rid]=rid
                    self._continuous_update(cid,cursor=cursor)
                continue
            reason=run.get('diagnostic') or run.get('reason') or '图片评估运行失败'
            kind={'authentication':'auth','network':'transient','timeout':'transient'}.get(run.get('reason'))
            if kind:raise MaterialWait(reason,kind=kind,provider=run['provider'],role='image_assess',
                                       selection=dict(model=run['requested_model'],effort=run['requested_effort']))
            raise Rejected(reason)

    @staticmethod
    def _grid_frames(seg,shots):
        frames=seg.get('cells')
        ids={s['id'] for s in shots}
        if isinstance(frames,list) and len(frames)==9 and all(isinstance(f,dict) and f.get('shotId') in ids and isinstance(f.get('visual'),str) and f['visual'].strip() for f in frames):
            return frames
        if not shots:raise Rejected('九宫格段缺少镜头：'+seg['id'])
        ordered=sorted(shots,key=lambda s:s.get('order',0))
        return [dict(shotId=s['id'],visual=s.get('action','')) for s in (ordered[round(i*(len(ordered)-1)/8)] for i in range(9))]

    def _grid_artwork(self,cid,eid,plan_id,segments=None):
        from . import gridcontinuity
        plan=self._continuous_version(plan_id)
        matrix=self.cast_matrix(eid)
        owned=gridcontinuity.restore(self,cid,eid)
        current_grids={s['id'] for s in plan['segments'] if s['strategy']=='grid'}
        for sid,g in list(owned.items()):
            if sid in current_grids or (segments is not None and sid not in segments):continue
            board=g['versionId']
            for r in matrix['rows']:
                if r['segment']!=sid:continue
                for role,c in r['cells'].items():
                    if c.get('assetVersionId')!=board:continue
                    source=g.get('roleInputs',{}).get(role) or matrix['roster'].get(role,{}).get('assetVersionId')
                    if source:self.set_cast(eid,sid,role,'ok',source,note='分镜改用独立参考图',command_id=f'{cid}:restore-cast:{plan_id}:{sid}:{role}:{source}')
            owned.pop(sid)
            self._continuous_cursor(cid,gridArtwork=owned)
        from . import worksheetrefs
        selected_art = worksheetrefs.select(self,cid,eid,plan_id,plan,self.cast_matrix(eid),selected_segments=segments)
        items=[];keys={}
        for seg in plan['segments']:
            if seg['strategy']!='grid' or (segments is not None and seg['id'] not in segments):continue
            sid=seg['id'];shots=[s for s in plan['shots'] if s['segment']==sid]
            roles={r for s in shots for r in s.get('visibleRoles',[])}
            refs=[d['master'] for d in self._continuous_record(cid)['cursor'].get('productDrawings',{}).get(sid,[])]
            for role in sorted(roles):
                cell=next((r['cells'].get(role,{}) for r in matrix['rows'] if r['segment']==sid),{})
                vid=cell.get('assetVersionId')
                if vid and self.asset_version(vid)['grid']:
                    vid=owned.get(sid,{}).get('roleInputs',{}).get(role) or matrix['roster'].get(role,{}).get('assetVersionId')
                if vid:refs.append(vid)
            refs.extend(selected_art.get(sid, []))
            frames=self._grid_frames(seg,shots)
            prompt='本段故事板，三行三列等大九格，按阅读顺序展示关键动作，无文字。'+str(seg.get('gridPrompt') or '')+' '+dumps(frames)
            drawings=self._continuous_record(cid)['cursor'].get('productDrawings',{}).get(sid,[])
            if drawings:prompt+=' 商品使用位置：'+dumps([dict(shot=d['shotId'],intent=d['intent']) for d in drawings])
            inputs=list(dict.fromkeys(refs))[:16]
            prior=owned.get(sid,{})
            replacements=self._continuous_record(cid)['cursor'].get('reviewReplacements',{})
            # Keep accepted artwork when only a visually reviewed source was repaired.
            original_inputs=prior.get('inputs',[])
            if prior.get('prompt')==prompt and {replacements.get(v,v) for v in original_inputs}==set(inputs):continue
            basis=sha256_bytes(canonical([sid,prompt,inputs]))
            if owned.get(sid,{}).get('basis')==basis:continue
            with connect(self.db_path) as db:
                if grid_locked(self,db,eid,sid,prior.get("versionId")):continue
            keys[sid]=basis
            items.append(dict(prompt=prompt,inputs=inputs,segments=[sid],basis=basis,target=dict(name=sid+' 九宫格',category='grid',grid=True,roles=sorted(roles))))
        if items:
            receipts=self._continuous_record(cid)['cursor'].get('gridBatches',{})
            fresh=[item for item in items if item['basis'] not in receipts]
            if fresh:
                opts=self._image_options(eid,self._image_channel(cid,eid))
                job=self.create_batch(eid,operation='generate',items=fresh,command_id=cid+':grids:'+sha256_bytes(canonical(fresh)),**opts)
                receipts.update({item['basis']:job['batchId'] for item in fresh})
                self._continuous_cursor(cid,gridBatches=receipts)
            waiting=[];failed=[];interrupted=[];blocked=[]
            wake=self._continuous_record(cid)['cursor'].get('autoScope') or []
            for bid in dict.fromkeys(receipts[item['basis']] for item in items):
                batch=self.batch_view(bid)
                if not batch['authorization']:self.authorize_batches(eid,{bid:batch['summary_hash']},cid+':grid-auth:'+bid)
                for turn in range(2):
                    if self.batch_view(bid)['state'] in ('authorized','partial'):self.execute_batch(bid)
                    batch=self.batch_view(bid)
                    retry=[]
                    for r in batch['requests']:
                        if r['replaced']:continue
                        item=batch['spec']['items'][r['sourceOrdinal']-1];sid=item['segments'][0]
                        if keys.get(sid)!=item['basis'] or receipts.get(item['basis'])!=bid:continue
                        if r['state']=='succeeded':
                            self._expert_rule_result(cid, 'plan', 'grid:'+sid, r['asset_version_id'], '08 九宫格 '+sid)
                            owned[sid]=dict(roleInputs={role:source for role,source in owned.get(sid,{}).get('roleInputs',{}).items() if source in item['inputs']},versionId=r['asset_version_id'],basis=item['basis'],inputs=item['inputs'],prompt=item['prompt'],title='本段九宫格：'+'；'.join(str(s.get('action','')) for s in plan['shots'] if s['segment']==sid)[:120])
                        elif r['state'] in ('failed','confirmed_not_executed'):
                            replacement = self._replacement_image_batch(cid,eid,batch,r)
                            if replacement:
                                receipts[item['basis']] = replacement
                                self._continuous_cursor(cid,gridBatches=receipts,gridArtwork=owned)
                                from .continuous import UserChange
                                raise UserChange()
                            external = image_block(r.get('error') or '')
                            if external:
                                provider = 'codex' if external=='auth' and r['provider']=='codex-native' else r['provider']
                                block = self._recovery_block('grid:'+sid,external,provider=provider,role='image',
                                                             model=r['model'],batchIds=[bid])
                                if turn==0 and block['id'] in wake:
                                    retry.append(r['id'])
                                else:
                                    blocked.append(block)
                            elif r.get('error') in (INTERRUPTED_IMAGE, TRANSPORT_FAILURE):
                                if turn==0:retry.append(r['id'])
                                else:interrupted.append(sid)
                            elif not r['replaces_id'] and turn==0:retry.append(r['id'])
                            else:failed.append(sid)
                        elif bid not in waiting:waiting.append(bid)
                    if not retry:break
                    for rid in retry:self.resubmit_request(rid,f'{cid}:grid-resubmit:{rid}')
                self._continuous_cursor(cid,gridArtwork=owned)
            if blocked:
                self._continuous_problem(cid,'九宫格出图等待额度或凭证恢复',blocks=blocked)
            if interrupted:
                self._continuous_problem(cid,'九宫格连接中断，等待补图：'+'、'.join(interrupted),blocks=[self._recovery_block('grid:'+sid,'transient',role='image') for sid in interrupted])
            if failed:
                # A storyboard is a drawing strategy. Preserve the shots and use
                # the segment's actual base references when the drawing service fails.
                edited_segments=[dict(seg,strategy='flex') if seg['id'] in failed else seg for seg in plan['segments']]
                art=self._continuous_art(eid,'plan')
                update=self.save_manual(art['id'],plan_id,dict(segments=edited_segments),f'{cid}:grid-flex:{plan_id}:'+','.join(sorted(set(failed))),note='九宫格出图失败，本段改用独立参考图')
                vid=self._continuous_internal_version(cid,update['versionId'])
                self._continuous_adopt(cid,'plan',vid)
                from .continuous import UserChange
                raise UserChange()
            if waiting:
                self._continuous_problem(cid,'九宫格原请求尚未返回',blocks=[self._recovery_block('run:plan:grid','image_wait',role='image',batchIds=[bid]) for bid in waiting])
        decided = set()
        if current_grids:
            with connect(self.db_path) as db:
                decided = {tuple(r) for r in db.execute(
                    "SELECT ref,json_extract(detail,'$.cell'),json_extract(detail,'$.revision') FROM ai_decision "
                    "WHERE episode_id=? AND kind='choose_image' AND reverted_at IS NULL "
                    "AND json_extract(detail,'$.recordKind')='delivery_grid_binding' "
                    "AND json_extract(detail,'$.planVersionId')=?", (eid,plan_id))}
        for seg in plan['segments']:
            if seg['strategy']!='grid' or (segments is not None and seg['id'] not in segments):continue
            sid=seg['id'];g=owned[sid];vid=g['versionId'];shots=[s['id'] for s in plan['shots'] if s['segment']==sid]
            self._continuous_bind(cid,vid,shots,plan_id,'grid:'+sid,g['basis'],'本段九宫格',self._continuous_image_rule(eid,vid))
            for d in self._continuous_record(cid)['cursor'].get('productDrawings',{}).get(sid,[]):
                self.save_product_placement(eid,d['code'],d['shotId'],d['intent'],vid,'',f'{cid}:drawn-product:{plan_id}:{vid}:{d["code"]}:{d["shotId"]}')
            group=[s for s in plan['shots'] if s['segment']==sid]
            frames=self._grid_frames(seg,group)
            existing={r['cell']:r for r in self.grid_bindings(eid,vid)}
            for cell,frame in enumerate(frames,1):
                old=existing.get(cell,{})
                if (vid, cell, old.get('revision')) in decided:continue
                if (old.get('plan_version_id'),old.get('shot_id'))!=(plan_id,frame['shotId']):
                    self.set_grid_cell(eid,vid,cell,old.get('revision',0),plan_id,frame['shotId'],0,f'{cid}:grid-cell:{vid}:{plan_id}:{cell}')
            replacements=self._continuous_record(cid)['cursor'].get('reviewReplacements',{})
            effective_inputs={replacements.get(v,v) for v in g.get('inputs',[])}
            sources=g.setdefault('roleInputs',{})
            for role,c in next(r['cells'] for r in matrix['rows'] if r['segment']==sid).items():
                bound=c.get('assetVersionId')
                if c.get('status')!='ok' or not bound or bound==vid:continue
                if not self.asset_version(bound)['grid']:
                    sources[role]=bound
                if sources.get(role) not in effective_inputs:continue
                # The creation receipt proves the drawing source, not visual fidelity.
                self._continuous_cursor(cid,gridArtwork=owned)
                self.set_cast(eid,sid,role,'ok',vid,note='本段九宫格以已绑定的角色参考版本绘制：'+sources[role],opening_confirmed=True,command_id=f'{cid}:board-cast:{sid}:{role}:{vid}')
        gridcontinuity.reconcile(self,cid,eid,plan_id,owned,segments=segments)
        return {s['id']:owned[s['id']] for s in plan['segments'] if s['strategy']=='grid' and (segments is None or s['id'] in segments)}

    def _review_board_grids(self,cid,eid,plan_id,grids):
        """08 owns its storyboard artwork. Adopted worksheet images are read-only references."""
        from . import referenceops, workflow
        plan=self._continuous_version(plan_id)
        for segment,initial in grids.items():
            group=[s for s in plan['shots'] if s['segment']==segment]
            shot_basis={s['id']:referenceops.shot_basis(s) for s in group}
            board=initial
            while True:
                vid=board['versionId']
                with connect(self.db_path) as db:
                    if grid_locked(self,db,eid,segment,vid):break
                repaired=board.get('reviewShotScope',{})
                ids=repaired.get('shots') if repaired.get('basis')==shot_basis else list(shot_basis)
                shots=[s for s in group if s['id'] in ids]
                seg=next(s for s in plan['segments'] if s['id']==segment)
                cells=[dict(cell=i,shotId=f['shotId']) for i,f in enumerate(self._grid_frames(seg,group),1) if f['shotId'] in ids]
                if repaired.get('basis')==shot_basis and repaired.get('cells'):
                    cells=[f for f in cells if f['cell'] in repaired['cells']]
                source_ids=board['inputs']
                if len(shots)<len(group):
                    from .worksheet import board_source_rows
                    with connect(self.db_path) as db:refs=self._plan_review_refs(db,eid,plan)
                    sources={r['adopted_version_id']:r for r in board_source_rows(self,eid)}
                    roles={role for shot in shots for role in shot.get('visibleRoles',[])}
                    props={key for shot in shots for key in shot.get('propStates',{})}
                    source_ids=[v for v in source_ids if set(ids).intersection(refs.get(v,{}).get('shots',[]))
                                or CATEGORIES.get(sources.get(v,{}).get('kind'))=='scene'
                                or sources.get(v,{}).get('role_id') in roles or sources.get(v,{}).get('need_key') in props]
                scope=dict(segment=segment,shots=shots,cells=cells,sourceIds=source_ids)
                stamp=sha256_bytes(canonical([vid,scope]))
                if board.get('checkedShotUse')==stamp:break
                use=dict(versionId=vid,title='仅核对本段点名镜头',shotIds=ids)
                context=dict(gridPurposes=[use],boardShots=scope)
                job=self.prepare_image_assess(eid,[vid],f'{cid}:board-image:{stamp}',context=context,episode_review=True)
                self._continuous_execute(cid,job['runId'])
                actual=self._continuous_record(cid)['cursor']['runId']
                try:
                    assessments=self.finish_image_assess(actual)
                except Rejected as exc:
                    retry=self.prepare_image_assess(eid,[vid],f'{cid}:board-image-format:{actual}',
                        context=dict(context,correction=str(exc)),episode_review=True)
                    self._continuous_execute(cid,retry['runId'])
                    assessments=self.finish_image_assess(self._continuous_record(cid)['cursor']['runId'])
                from .materialcontext import material_context
                with connect(self.db_path) as db:
                    sources=material_context(db,eid,[dict(assetVersionId=v,shots=ids,role='本镜头既定参考') for v in source_ids])
                material=dict(scope,targetVersionIds=[vid],assessments=assessments,codeMap={'I1':vid},references=sources,
                              candidates=[dict(versionId=vid,code='I1')],imageIds=list(dict.fromkeys([vid,*source_ids])))
                def validate(answer):
                    errors=validate_image_choices(answer,{vid},{vid},{vid},set(),{'I1':vid})
                    if errors:return errors
                    choice=image_choice_decisions(answer,{'I1':vid},{vid})[vid]
                    if choice['action']=='repair':
                        try:
                            board_repair_regions(choice,cells)
                        except ValueError as exc:
                            return [str(exc)]
                    return []
                answer,_=self._continuous_bounded_json(cid,'选图决定',stamp,
                    '第一张是本段九宫格，其余为已定参考。只核对所列镜头的实际用图。场景格局与固定设施沿用原图，'
                    '通过机位和表演解决空间关系。仅可修九宫格中点名的镜头，保留其他格。'
                    'reply 按每个 versionId 或短代号返回 {"I1":{"action":"use 或 repair","reason":"具体依据","shotIds":["需要修的镜号"]}}。'+GRID_REGION_GUIDE,
                    material,validate,stage='plan')
                decision=image_choice_decisions(answer,{'I1':vid},{vid})[vid]
                if decision['action']=='use':
                    artwork=self._continuous_record(cid)['cursor']['gridArtwork']
                    artwork[segment]['checkedShotUse']=stamp
                    self._continuous_cursor(cid,gridArtwork=artwork)
                    break
                key='grid:'+segment
                regions=board_repair_regions(decision,cells)
                marked=sorted({r['cell'] for r in regions})
                affected=[f for f in cells if f['cell'] in marked]
                named=list(dict.fromkeys(f['shotId'] for f in affected))
                review=dict(selected={key:vid},decisions={vid:decision},actionProtocol=1,boardSourceIds=source_ids,
                            markupRegions=regions,reviewShotScope=dict(basis=shot_basis,shots=named,cells=marked))
                issues=[dict(where=s,cells=[f['cell'] for f in affected if f['shotId']==s],text=decision['reason'])
                        for s in named]
                try:
                    failure=self._repair_review_image(cid,eid,review,(key,issues))
                except MaterialWait as exc:
                    self._continuous_problem(cid,exc.reason,blocks=[self._recovery_block('need:'+key,**exc.waiting())])
                if failure:
                    segments=[dict(s,strategy='flex') if s['id']==segment else s for s in plan['segments']]
                    art=self._continuous_art(eid,'plan')
                    saved=self.save_manual(art['id'],plan_id,dict(segments=segments),f'{cid}:board-flex:{vid}',note='本段九宫格修图失败，沿用独立参考图')
                    updated=self._continuous_internal_version(cid,saved['versionId'])
                    if candidate:=workflow.binding_candidate.get():candidate['version']=updated
                    else:self._continuous_adopt(cid,'plan',updated)
                    self._grid_artwork(cid,eid,updated,segments={segment})
                    plan_id,plan=updated,self._continuous_version(updated)
                    break
                board=self._grid_artwork(cid,eid,plan_id,segments={segment})[segment]

    def _episode_image_review(self,cid,eid,rows,grids=None):
        from .continuous import PROGRESS, production_position
        run=self._continuous_record(cid)
        cursor=run['cursor']
        if run['mode']!='fix' and production_position(cursor)>=PROGRESS.index('plan'):
            if grids and production_position(cursor)==PROGRESS.index('plan'):
                plan_id=self._continuous_art(eid,'plan')['adopted_version_id']
                self._review_board_grids(cid,eid,plan_id,grids)
            return
        review=cursor.get('episodeImageReview',{})
        from .effectiveversions import image_choice
        with connect(self.db_path) as db:
            rows = [n for n in rows if not image_choice(self, db, eid, n['need_key'])]
        if set(review.get('selected', {})) - ({n['need_key'] for n in rows} | {'grid:'+sid for sid in grids or {}}):
            review = {}
        signature={n['need_key']:n['adopted_version_id'] for n in rows if n['adopted_version_id']}
        signature.update({'grid:'+sid:g['versionId'] for sid,g in (grids or {}).items()})
        purpose_signature=sha256_bytes(canonical([{k:n.get(k) for k in ('need_key','description','kind','role_id','state_id')} for n in rows]))
        if review.get('done'):
            if review.get('protocol')==4 and review.get('current')==signature and review.get('purposes')==purpose_signature:return
            review={}
        if not review:
            # Only new episode artwork needs a visual pass. Preserve earlier independent assessments on resume,
            # while never treating expert state-observation backfill (including legacy records) as independent review.
            def _is_observation_only(rec):
                kind = rec['body'].get('recordKind')
                if kind == 'observation': return True
                if kind == 'independent_review': return False
                try:
                    with connect(self.db_path) as db:
                        r = db.execute('SELECT manifest_relpath FROM run WHERE id=?', (rec['run_id'],)).fetchone()
                    if not r or not r['manifest_relpath']: return False
                    manifest, _ = self.store.load_manifest(r['manifest_relpath'])
                    spec = manifest.get('imageAssessment') or {}
                    if spec.get('coarse'): return False
                    if spec.get('observationOnly'): return True
                    for entry in self.store.manifest_texts(manifest):
                        if entry.get('role') == 'image_assess_context' and '复看这张已采用的状态图' in (entry.get('text') or ''):
                            return True
                except Exception:
                    return False
                return False
            prior=[r for r in self.image_assessments(eid) if not _is_observation_only(r)]
            known={r['version_id'] for r in prior}
            uses={}
            for rec in prior:
                use=rec['body'].get('assessedUse')
                if use is None:
                    with connect(self.db_path) as db:
                        stored=db.execute('SELECT manifest_relpath FROM run WHERE id=?',(rec['run_id'],)).fetchone()
                    if stored and stored[0]:
                        manifest,_=self.store.load_manifest(stored[0])
                        use=next((p for p in manifest.get('imageAssessment',{}).get('purposes',[]) if p.get('needId')==rec['need_id'] and p['versionId']==rec['version_id']),None)
                if use:uses[(rec['need_id'],rec['version_id'])]=use
            selected={}
            for n in rows:
                vid=n['adopted_version_id']
                state=cursor.get('images',{}).get(n['need_key'],{})
                inherited=False
                use=uses.get((n['id'],vid),{})
                same_use=bool(use and all(use.get(a)==n.get(b) for a,b in [('description','description'),('kind','kind'),('roleId','role_id'),('stateId','state_id')]))
                if vid:
                    with connect(self.db_path) as db:
                        inherited=bool(db.execute('SELECT 1 FROM episode_role_baseline WHERE episode_id=? AND asset_version_id=?',(eid,vid)).fetchone())
                        entry=state.get('libraryEntries',{}).get(vid)
                        if entry:
                            prior=db.execute("SELECT observation,usage,status FROM library_entry WHERE id=?",(entry,)).fetchone()
                            inherited=inherited or bool(prior and prior['observation'] and prior['status'] in ('approved','limited') and prior['usage']==n['description'])
                if vid and not same_use and not inherited:
                    selected[n['need_key']]=vid
            grid_uses=[]
            for sid,g in (grids or {}).items():
                if g['versionId'] not in known:
                    selected['grid:'+sid]=g['versionId']
                    grid_uses.append(dict(versionId=g['versionId'],title=g['title']))
            if not selected:
                self._continuous_cursor(cid,episodeImageReview=dict(done=True,protocol=4,current=signature,purposes=purpose_signature))
                return
            retry_tag = f":r{review_retry}" if (review_retry := self._continuous_record(cid)['cursor'].get('imageReviewRetry', 0)) else ''
            job=self.prepare_image_assess(eid,list(dict.fromkeys(selected.values())),cid+':whole-image-review:'+sha256_bytes(canonical(selected))+retry_tag,context=dict(gridPurposes=grid_uses),episode_review=True,
                                          expert07=any(not key.startswith('grid:') for key in selected))
            review=dict(protocol=4,runId=job['runId'],selected=selected)
            self._continuous_cursor(cid,episodeImageReview=review)
        self._continuous_cursor(cid,stage='assets',phase='image_review')
        if 'fixes' not in review:
            for attempt in range(2):
                self._continuous_execute(cid,review['runId'])
                actual=self._continuous_record(cid)['cursor']['runId']
                try:
                    assessments=self.finish_image_assess(actual)
                    break
                except Rejected as exc:
                    if review.get('invalidRun'):
                        from .continuous import Halt
                        self._continuous_update(cid,state='failed',reason='独立评图补交后仍无法读取：'+str(exc))
                        raise Halt()
                    uses=[dict(versionId=vid,title=(grids or {})[key[5:]]['title'])
                          for key,vid in review['selected'].items() if key.startswith('grid:') and key[5:] in (grids or {})]
                    retry=self.prepare_image_assess(eid,list(dict.fromkeys(review['selected'].values())),
                        cid+':image-review-correction:'+actual,context=dict(gridPurposes=uses,correction=str(exc)),episode_review=True,
                        expert07=any(not key.startswith('grid:') for key in review['selected']))
                    review.update(invalidRun=actual,runId=retry['runId'])
                    self._continuous_cursor(cid,episodeImageReview=review)
            by_id={a['versionId']:a for a in assessments}
            choice_material=self._image_choice_material(eid,assessments)
            candidate_ids={c['versionId'] for c in choice_material['candidates']}
            grid_ids={v for v in candidate_ids if self.asset_version(v)['grid']}
            scope = postimage.SCOPE if set(by_id)-grid_ids else ''
            code_to_id = choice_material.get('codeMap') or {}
            def validate_choices(answer):
                return validate_image_choices(answer,by_id,candidate_ids,grid_ids,choice_material['directorRequired'],code_to_id=code_to_id)
            choices,_=self._continuous_bounded_json(cid,'选图决定',review['runId'],
                '你是本集选图最终拍板专家。阅读本轮实际图版的独立评审与图片。reply 按每个 versionId 或图版短代号（如 I1）返回 {"action":"use/repair/reuse","reason":"独立评定依据或具体修法","versionId":"reuse 时选择的候选短代号或编号"}。'
                '有 submittedOrders 的图版对照该版实投出图词与实际参考图核对用途，参考图不增加可选范围。修图时指出原要求、可见偏差及具体改法。无记录的原图直接按用途看图。'
                '完整 reply 格式为 {"I1":{"action":"use","reason":"依据"},"I2":{"action":"reuse","reason":"依据","versionId":"I3"}}。'
                '只对 targetVersionIds 列出的图版作决定，顶层键必须与该列表完全一致。candidates 是可换用的候选范围，未列入 targetVersionIds 的候选只可作为 reuse 的 versionId，不另行作决定。'
                '独立评审仅作参考，不得盲目全盘接受：即使独审标出了缺陷，只要经你评定不影响镜头识别、角色身份或核心道具用途，'
                '就有权拒绝修图、直接选 use 并写明驳回/放行理由；确需修图时选 repair 并写清具体修法。'+scope+REGION_GUIDE,
                choice_material, validate_choices, stage='asset_design')
            choices=image_choice_decisions(choices, code_to_id=code_to_id, valid_ids=set(by_id)|candidate_ids)
            choices={vid:decision if vid in grid_ids else postimage.choice(decision) for vid,decision in choices.items()}
            review['decisions']=choices
            review['actionProtocol']=1
            fixes_by_vid={}
            for vid,decision in choices.items():
                if decision['action'] in ('repair','reuse'):
                    fixes_by_vid[vid]=[dict(type='other',where='画面',text=decision['reason'])]
            for key,vid in review['selected'].items():
                if key.startswith('grid:'):continue
                need=self._need(eid,key)
                if need['adopted_version_id']==vid and vid not in fixes_by_vid:
                    self._image_choose(cid,need,dict(by_id[vid],critical=[],reason=choices[vid]['reason']))
            review['fixes']={key:fixes_by_vid[vid] for key,vid in review['selected'].items() if vid in fixes_by_vid}
            self._continuous_cursor(cid,episodeImageReview=review)
        fixes=list(review['fixes'].items())
        if fixes:
            # A corrected board must use the actual repaired sources, including on resume.
            for grid_pass in (False,True):
                group=[entry for entry in fixes if entry[0].startswith('grid:')==grid_pass]
                if not group:continue
                waits=[];failures=[]
                with ThreadPoolExecutor(max_workers=min(len(group),self._image_parallelism(cid))) as pool:
                    for (key,_),job in zip(group,[pool.submit(self._repair_review_image,cid,eid,review,entry) for entry in group]):
                        try:
                            result=job.result()
                            if result:failures.append(result)
                        except MaterialWait as exc:
                            waits.append((key,exc))
                        except (Conflict,Rejected) as exc:
                            self._continuous_checkpoint(cid)
                            failures.append((key,str(exc)))
                if waits:
                    self._continuous_problem(cid,'；'.join(exc.reason for _,exc in waits),
                        blocks=[self._recovery_block('need:'+key,**exc.waiting()) for key,exc in waits])
                if failures and grid_pass:
                    plan_id=self._continuous_art(eid,'plan')['adopted_version_id']
                    plan=self._continuous_version(plan_id)
                    failed={k[5:] for k,_ in failures}
                    segments=[dict(seg,strategy='flex') if seg['id'] in failed else seg for seg in plan['segments']]
                    if segments!=plan['segments']:
                        art=self._continuous_art(eid,'plan')
                        update=self.save_manual(art['id'],plan_id,dict(segments=segments),f'{cid}:repair-flex:{plan_id}',note='修图未取得九宫格，沿用本段独立参考')
                        new_plan=self._continuous_internal_version(cid,update['versionId'])
                        from .workflow import binding_candidate
                        if candidate:=binding_candidate.get():
                            candidate['version']=new_plan
                        else:
                            self._continuous_adopt(cid,'plan',new_plan)
                        self._continuous_products(cid)
                elif failures:
                    remaining=[]
                    for key,reason in failures:
                        need=self._need(eid,key)
                        vid=review['selected'][key]
                        if need['adopted_version_id'] not in (None,vid):
                            with cursor_lock(cid):
                                replacements=self._continuous_record(cid)['cursor'].get('reviewReplacements',{})
                                self._continuous_cursor(cid,reviewReplacements={**replacements,vid:need['adopted_version_id']})
                            continue
                        remaining.append((key,reason))
                    if not remaining:continue
                    from .continuous import Halt
                    self._continuous_update(cid,state='failed',reason='局部修图及重出均未取得素材：'+dumps(remaining))
                    raise Halt()
            imagenotes.verify(self, cid, eid, set(review['fixes']))
            plan_id=(self._continuous_art(eid,'plan') or {}).get('adopted_version_id')
            try:
                if plan_id:self._apply_review_replacements(cid,eid)
            except (Conflict,Rejected) as exc:
                self._continuous_checkpoint(cid)
                from .continuous import Halt
                self._continuous_update(cid,state='failed',reason='修正版绑定无法接续：'+str(exc))
                raise Halt()
            self._image_fill_records(cid)
            if plan_id:self._grid_artwork(cid,eid,plan_id)
            # A newly introduced existing file still needs its own evidence. This
            # supplements the current batch; it never resends the repaired images.
            reused={d.get('versionId') for d in review.get('decisions',{}).values() if d.get('action')=='reuse'}
            assessed={r['version_id'] for r in self.image_assessments(eid) if r['body'].get('recordKind')=='independent_review'}
            extra=[n for n in self.asset_worksheet(eid)['rows'] if n['adopted_version_id'] in reused-assessed]
            if extra:
                self._continuous_cursor(cid,episodeImageReview={})
                self._episode_image_review(cid,eid,extra)
        finals=self._continuous_record(cid)['cursor'].get('gridArtwork',{})
        current={n['need_key']:n['adopted_version_id'] for n in self.asset_worksheet(eid)['rows'] if n['adopted_version_id']}
        current.update({'grid:'+sid:g['versionId'] for sid,g in finals.items()})
        self._continuous_cursor(cid,episodeImageReview=dict(review,protocol=4,done=True,current=current,purposes=purpose_signature,finalVersions=[g['versionId'] for g in finals.values()]))

    def _review_image_batch_result(self,cid,eid,batch_id,scope,*,check_prompt=False):
        cursor=self._continuous_record(cid)['cursor']
        batch=self.batch_view(batch_id)
        def before_send(order):
            if not check_prompt:
                return
            self._continuous_checkpoint(cid)
            key=scope.partition(':')[2]
            if not order['spec']['items'][0].get('imageProof') and imageorder.retire(self,order['id'],key):
                raise imageorder.StaleProof(key,order['id'])
        while True:
            if any(r['state']=='pending' for r in batch['requests']):
                before_send(batch)
            if not batch['authorization']:
                self.authorize_batches(eid,{batch['id']:batch['summary_hash']},cid+':repair-auth:'+batch['id'])
            if self.batch_view(batch['id'])['state'] in ('authorized','partial'):
                self.execute_batch(batch['id'])
            batch=self.batch_view(batch['id'])
            req=next(r for r in batch['requests'] if not r.get('replaced'))
            if req['state']=='failed' and req.get('replaces_id'):
                with connect(self.db_path) as db:
                    manual=db.execute("""SELECT 1 FROM ai_decision WHERE continuous_id=? AND ref=?
                        AND kind='regenerate_image' AND json_extract(detail,'$.directorGridRetry') IS NOT NULL
                        AND json_extract(detail,'$.replacementRequestId')=?""",(cid,batch['id'],req['id'])).fetchone()
                if manual:
                    from .continuous import Halt
                    self._continuous_update(cid,state='failed',reason='九宫格手动补发失败，未继续派发。'+(req.get('error') or ''))
                    raise Halt()
            replacement=self._replacement_image_batch(cid,eid,batch,req)
            if not replacement:
                break
            batch=self.batch_view(replacement)
        req=next(r for r in batch['requests'] if not r.get('replaced'))
        if req['state']=='succeeded':
            return req['asset_version_id'], None
        if req['state'] not in ('failed','confirmed_not_executed','cancelled'):
            raise MaterialWait('修图等待原请求回执',kind='image_wait',role='image',batchIds=[batch['id']])
        error=req.get('error') or req['state']
        external=image_block(error)
        if error in (INTERRUPTED_IMAGE, TRANSPORT_FAILURE):external='transient'
        if external and (external=='transient' or not req.get('replaces_id')):
            provider='codex' if external=='auth' and req['provider']=='codex-native' else req['provider']
            block=self._recovery_block(scope,external,provider=provider,role='image',batchIds=[batch['id']],model=req['model'])
            if block['id'] in (cursor.get('autoScope') or []) or (external=='transient' and cursor.get('autoScope') is None and cursor.get('resumedAt')):
                self.resubmit_request(req['id'],f'{cid}:repair-resume:{req["id"]}')
                before_send(batch)
                self.execute_batch(batch['id'])
                req=next(r for r in self.batch_view(batch['id'])['requests'] if not r.get('replaced'))
                if req['state']=='succeeded':
                    return req['asset_version_id'], None
                if req['state'] not in ('failed','confirmed_not_executed','cancelled'):
                    raise MaterialWait('修图等待补发请求回执',kind='image_wait',role='image',batchIds=[batch['id']])
                error=req.get('error') or req['state']
            else:
                raise MaterialWait(error,kind=external,provider=provider,role='image',batchIds=[batch['id']],selection=dict(model=req['model']))
        if error in (INTERRUPTED_IMAGE, TRANSPORT_FAILURE):
            raise MaterialWait(error,kind='transient',provider=req['provider'],role='image',batchIds=[batch['id']])
        return None,error

    def _repair_review_image(self,cid,eid,review,entry,*,refreshed=False):
        key,issues=entry
        original=review['selected'][key]
        cursor=self._continuous_record(cid)['cursor']
        if original in cursor.get('reviewReplacements',{}) and not review.get('noteCheck'):return
        grid=key.startswith('grid:')
        if grid:
            with connect(self.db_path) as db:
                if grid_locked(self,db,eid,key[5:],original):return
        else:
            from .effectiveversions import image_choice
            with connect(self.db_path) as db:
                if image_choice(self, db, eid, key):
                    return
        def repair_job(operation):
            command=f'{cid}:repair-image:{original}:{operation}'
            if review.get('noteCheck'):
                command += ':' + review['noteCheck'] + ':' + key
            return imageorder.repair_receipt(self,command)

        decision=review.get('decisions',{}).get(original,{})
        if not grid:
            issues=postimage.physical_issues(issues)
            if not issues and (entry[1] or decision.get('action')!='reuse'):
                # An old lettering-only repair can still have a real paid receipt.
                # Retire only the unsent part, without opening a new repair or a selection.
                for operation in ('edit','generate'):
                    _,job,_=repair_job(operation)
                    if not job:
                        continue
                    bid=job['batchId']
                    imageorder.retire(self,bid,key)
                    if any(not r.get('replaced') and r['state'] in ('unknown','submitted')
                           for r in self.batch_view(bid)['requests']):
                        raise MaterialWait('修图等待原请求回执',kind='image_wait',role='image',batchIds=[bid])
                return
        if not review.get('actionProtocol') and not any(
                job or retired for _,job,retired in map(repair_job,('edit','generate'))):
            material=self._image_choice_material(eid,[dict(versionId=original,expertInstruction=decision.get('reason'),issues=issues)])
            allowed={c['versionId'] for c in material['candidates']}
            def validate_legacy(a):
                if isinstance(a,dict) and a.get('reason'):
                    if a.get('action')=='repair':
                        if not grid and 'regions' in a:
                            repair_regions(a['regions'])
                        return []
                    if a.get('action')=='reuse' and a.get('versionId') in allowed and a['versionId']!=original:
                        return []
                return ['动作或候选无效']
            decision,_=self._continuous_bounded_json(cid,'旧修图操作补齐',original,
                '保留原专家要求，仅补齐执行动作。需要读已有文件选 reuse，确需编辑像素选 repair。'
                'reply {"action":"reuse/repair","versionId":"reuse 时的候选编号","reason":"原要求及执行办法"}。'+('' if grid else postimage.SCOPE+REGION_GUIDE),material,
                validate_legacy,stage='asset_design')
            if not grid:
                decision=postimage.choice(decision)
                if decision['action']=='use':
                    return
            issues=[dict(type='other',where='画面',text=decision['reason'])]
            with cursor_lock(cid):
                review.setdefault('decisions',{})[original]=decision
                self._continuous_cursor(cid,episodeImageReview=review)
        if decision.get('action')=='reuse':
            if not grid and postimage.choice(decision)['action']=='use':
                return
            fixed=decision['versionId']
            self._continuous_checkpoint(cid)
            if grid:raise Rejected('九宫格替换须由本段九宫格修订执行')
            need=self._need(eid,key)
            if need['adopted_version_id'] not in (None,original,fixed):return
            with transaction(self.db_path) as db:
                self._episode_image(db,eid,fixed)
                db.execute('INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)',(need['id'],fixed))
            self.set_asset_need(eid,key,need['revision'],'reuse',f'{cid}:review-reuse:{key}:{original}:{fixed}',version_id=fixed,reason=decision['reason'],continuous_id=cid)
            with cursor_lock(cid):
                changes=self._continuous_record(cid)['cursor'].get('reviewReplacements',{})
                self._continuous_cursor(cid,reviewReplacements={**changes,original:fixed})
            return
        if grid:
            sid=key[5:]
            artwork=cursor['gridArtwork'].get(sid)
            if not artwork or artwork['versionId']!=original:return
            inputs=artwork['inputs']
            prompt=artwork['prompt']
        else:
            need=self._need(eid,key)
            if need['adopted_version_id'] not in (None,original):
                with cursor_lock(cid):
                    changes=self._continuous_record(cid)['cursor'].get('reviewReplacements',{})
                    self._continuous_cursor(cid,reviewReplacements={**changes,original:need['adopted_version_id']})
                return
            inputs=[r['adopted_version_id'] for r in self.asset_worksheet(eid)['rows']
                    if r['need_key'] in need['depends_on'] and r['adopted_version_id']]
            with connect(self.db_path) as db:
                receipt=db.execute('SELECT r.*,b.spec FROM image_request r JOIN image_batch b ON b.id=r.batch_id WHERE r.asset_version_id=?',(original,)).fetchone()
            if receipt:
                inputs=json.loads(receipt['spec'])['items'][self._original_ordinal(receipt)-1].get('inputs',[])
            prompt=need['image_prompt'] or need['description']
        changes=cursor.get('reviewReplacements',{})
        if review.get('reviewShotScope'):
            inputs=list(dict.fromkeys(v for v in review['boardSourceIds'] if v!=original))
            if len(inputs)>=16:return key,'当前镜头的九宫格底图和参考图超过通道上限'
        else:
            inputs=list(dict.fromkeys(changes.get(v,v) for v in inputs if v!=original))
        reference_cards = review.get('referenceCards', {})
        if reference_cards:
            inputs = list(dict.fromkeys([*reference_cards.values(), *inputs]))
            inputs = [version for version in inputs if version != original]
            if len(inputs) >= 16:
                return key,'底图及所需参考图超过当前出图通道的 16 张上限'
        asset=self.asset_version(original)
        target=dict(assetId=asset['asset_id'],name=asset['name'],category=asset['category'],
                    roles=asset['roles'],grid=bool(asset['grid']),cellsMeta=asset['cells'])
        revised=None
        errors=[]
        check_prompt=not grid and not review.get('reviewShotScope')
        for operation in ('edit','generate'):
            command,job,retired=repair_job(operation)
            if not job:
                if operation=='edit' and len(inputs)>=16:continue
                prefix=''
                item=dict(target=target,inputs=inputs,segments=[sid] if grid else [])
                if operation=='edit' or reference_cards or review.get('reviewShotScope'):
                    item['inputs']=[original,*inputs]
                    prefix='以第一张为底图。'
                if reference_cards:
                    labels = '、'.join(f'{card} 为第{item["inputs"].index(version)+1}张' for card,version in reference_cards.items())
                    prefix = f'只修第一张（{key}），其余为本次核验的比例和空间参照。{labels}。'
                if review.get('reviewShotScope'):
                    item['cells']=sorted({cell for issue in issues for cell in issue.get('cells',[])})
                    if not item['cells']:return key,'未找到点名镜头对应的格子'
                    if review.get('markupRegions'):
                        item['markupRegions']=review['markupRegions']
                    numbers='、'.join(map(str,item['cells']))
                    prefix+=f'保留完整三行三列九宫格和原边界，按阅读顺序仅修第 {numbers} 格，其他格、场景布局不变。'+MARKUP_GUIDE
                elif not grid and operation=='edit' and decision.get('regions'):
                    item['markupRegions']=repair_regions(decision['regions'])
                    prefix+=MARKUP_GUIDE
                if check_prompt and retired and issues==entry[1]:
                    revised=imageorder.repair_body(self,eid,retired,need,prefix,item['inputs'])
                if revised is None:
                    revised=self._reviewed_image_prompt(cid,eid,key,prompt,issues,'局部修图')
                item['prompt']=prefix+revised
            try:
                if not job:
                    opts=self._image_options(eid,self._image_channel(cid,eid))
                    if operation not in self.image_providers_map[opts['provider']].capabilities['operations']:continue
                    if check_prompt:
                        proof=imageproof.ensure(self,cid,need,item['prompt'],repair=True,prefix=prefix)
                        if proof:
                            item['prompt']=proof['raw']
                            opts['prompt_proofs']={key:proof}
                    self._continuous_checkpoint(cid)
                    job=self.create_batch(eid,operation=operation,items=[item],command_id=command,**opts)
                fixed,error=self._review_image_batch_result(cid,eid,job['batchId'],'need:'+key,check_prompt=check_prompt)
                if fixed:
                    break
            except imageorder.StaleProof:
                if refreshed:
                    raise
                self._continuous_checkpoint(cid)
                return self._repair_review_image(cid,eid,review,entry,refreshed=True)
            except Rejected as exc:
                errors.append(str(exc))
                continue
            errors.append(error)
            if image_block(error):
                return key,error
        else:
            return key,'；'.join(errors) or '通道没有可用的修图方式'
        self._expert_rule_result(cid, 'plan' if grid else 'assets', 'grid:'+sid if grid else key, fixed,
                                 '08 九宫格 '+sid if grid else '07 素材图 '+key)
        if not grid:
            self._continuous_checkpoint(cid)
            need=self._need(eid,key)
            with transaction(self.db_path) as db:
                db.execute('INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)',(need['id'],fixed))
            if need['adopted_version_id']==original:
                self.adopt_asset_needs(eid,{key:dict(versionId=fixed,revision=need['revision'])},f'{cid}:repair-adopt:{key}:{fixed}',continuous_id=cid)
            else:
                fixed=need['adopted_version_id']
                if not fixed:raise Conflict('修图期间工作单采用状态已变化')
            self._image_state(cid,key,selected=fixed)
        with cursor_lock(cid):
            cursor=self._continuous_record(cid)['cursor']
            changes={**cursor.get('reviewReplacements',{}),original:fixed}
            if grid:
                cursor['gridArtwork'][sid]['versionId']=fixed
                if review.get('reviewShotScope'):
                    cursor['gridArtwork'][sid]['reviewShotScope']=review['reviewShotScope']
            self._continuous_cursor(cid,gridArtwork=cursor.get('gridArtwork',{}),reviewReplacements=changes)


    def _apply_review_replacements(self,cid,eid):
        changes=self._continuous_record(cid)['cursor'].get('reviewReplacements',{})
        if not changes:return
        art=self._continuous_art(eid,'plan');plan_id=art['adopted_version_id']
        plan=self._continuous_version(plan_id)
        from . import referenceops
        self._continuous_checkpoint(cid)
        with transaction(self.db_path) as db:
            def apply_replacements():
                refs=self._plan_review_refs(db,eid,plan)
                ops=[dict(action='replace',shots=refs[old]['shots'],**{'from':old,'to':new},
                          purpose=refs[old]['role'],reason='按专家选图决定继承修正版用途')
                     for old,new in changes.items() if old in refs and old!=new]
                if ops:
                    db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                        (new_id(),cid,eid,'plan','expert_judgment',plan_id,'按专家选图决定替换实际引用',
                         dumps(dict(recordKind='image_replacement',operations=ops,shotBasis={s['id']:referenceops.shot_basis(s) for s in plan['shots']})),self.clock()))
                return dict(ok=True)
            self._command(db,f'{cid}:image-reference-replacements:{plan_id}:'+sha256_bytes(canonical(changes)),
                          'image_reference_replacements',[plan_id,changes],apply_replacements)
        for r in self.cast_matrix(eid)['rows']:
            for role,cell in r['cells'].items():
                old=cell.get('assetVersionId')
                if old in changes and cell.get('status')=='ok':
                    self.set_cast(eid,r['segment'],role,'ok',changes[old],note=cell.get('note') or '沿用本段身份绑定，替换修正版',
                                  cells=cell.get('cells',[]),opening_confirmed=cell.get('depictsMoment',{}).get('segment')==r['segment'],command_id=f'{cid}:repair-cast:{r["segment"]}:{role}:{changes[old]}')
        for lock in self.space_locks(eid):
            old=lock['versionId']
            if lock['status']=='confirmed' and old in changes:
                self.confirm_space_item(lock['id'],changes[old],command_id=f'{cid}:repair-lock:{lock["id"]}:{changes[old]}')
        artwork=self._continuous_record(cid)['cursor'].get('gridArtwork',{})
        for board in artwork.values():
            board['roleInputs']={role:changes.get(vid,vid) for role,vid in board.get('roleInputs',{}).items()}
        self._continuous_cursor(cid,gridArtwork=artwork)
        with transaction(self.db_path) as db:
            for old,new in changes.items():
                # A board can temporarily cover an explicitly confirmed state in the cast matrix.
                # Preserve its opening for a later grid-to-flex transition as well.
                image=self.asset_version(new,db)
                if image['category']=='state':
                    db.execute("""INSERT OR IGNORE INTO cast_opening(episode_id,sha256,segment_id)
                                  SELECT c.episode_id,?,c.segment_id FROM cast_opening c JOIN asset_version v ON v.sha256=c.sha256
                                  WHERE c.episode_id=? AND v.id=?""",(image['sha256'],eid,old))

    def _continuous_images(self,cid,only_keys=None):
        value=self._continuous_checkpoint(cid);eid=value['episode_id']
        self._continuous_cursor(cid,stage='assets',phase='images')
        design=self._continuous_art(eid,'asset_design')
        if not design or not design['adopted_version_id'] or value['cursor'].get('resumeProductDraft'):
            self._continuous_stage(cid,'asset_design')
        design=self._continuous_art(eid,'asset_design');vid=design['adopted_version_id']
        content=next(v['content'] for v in design['versions'] if v['id']==vid)
        from . import assetnoteexpert
        assetnoteexpert.prepare_current(self,eid,cid)
        self.initialize_asset_worksheet(eid,vid,f'{cid}:worksheet:{vid}')
        rows=self.asset_worksheet(eid)['rows']
        selected=None if only_keys is None else set(only_keys)
        if selected is not None:
            pending_keys={n['need_key'] for n in rows if not n['adopted_version_id'] and n['decision']!='text_only'}
            while True:
                required=({k for n in rows if n['need_key'] in selected for k in n['depends_on']} & pending_keys)-selected
                if not required:break
                selected.update(required)
            rows=[n for n in rows if n['need_key'] in selected]
        # Explicit library originals are already selected in the adopted design. Resolve
        # them before the generic candidate search or any fallback that drafts a prompt.
        with connect(self.db_path) as db:
            library_sources, source_errors = self._asset_library_sources(db,eid,content['assets'])
        if source_errors:
            raise Rejected('；'.join(source_errors))
        for need in rows:
            source = library_sources.get(need['need_key'])
            if not source or need['adopted_version_id'] or need['decision']=='text_only' or need['generation_requested']:
                continue
            if self._image_fixed_role(cid,need):
                continue
            key = need['need_key']
            self.set_asset_need(eid,key,need['revision'],'reuse',
                f'{cid}:library-original:{need["id"]}:{source["id"]}:{need["revision"]}',entry_id=source['id'],
                reason='沿用已采用素材清单指定的复用库原图',continuous_id=cid)
            vid = self._need(eid,key)['adopted_version_id']
            self._image_state(cid,key,selected=vid)
            self._continuous_log(cid,'assets','choose_image',vid,'沿用素材清单指定的复用库原图',dict(needKey=key,libraryEntryId=source['id']))
        self._image_product_links(cid,eid,[n for n in rows if n['need_key'] not in library_sources])
        for need in rows:
            try:self._image_catalog_reuse(cid,self._need(eid,need['need_key']))
            except (OSError,Rejected) as exc:
                self._continuous_problem(cid,'目录原图暂时无法取用：'+str(exc),
                    blocks=[self._recovery_block('need:'+need['need_key'],'transient',role='image')])
        waiting={}; tried=set(); held=set()
        cursor=self._continuous_record(cid)['cursor']
        if cursor.get('autoScope') is not None:
            previous={n['key']:n for n in cursor.get('stoppedNeeds',[])}
            for block in cursor.get('blocks',[]):
                if block['scope'].startswith('need:') and block['id'] not in cursor['autoScope']:
                    key=block['scope'][5:];held.add(key);tried.add(key)
                    waiting[key]=dict(previous.get(key,{**block,'reason':'等待恢复'}),running=False)
        # The pool creates threads on demand. The selected channel controls how
        # many items actually run, including when the director changes the limit.
        with ThreadPoolExecutor(max_workers=64,thread_name_prefix='continuous-image') as pool:
            return self._dispatch_image_needs(cid,eid,selected,tried,held,waiting,pool)

    def _dispatch_image_needs(self,cid,eid,selected,tried,held,waiting,pool):
        active={}
        while True:
            self._continuous_checkpoint(cid)
            rows=self.asset_worksheet(eid)['rows']
            if selected is not None:
                rows=[n for n in rows if n['need_key'] in selected]
            self.material_issues(eid)
            counted=[n for n in rows if n['decision']!='text_only']
            self._continuous_cursor(cid,stage='assets',phase='images',progress=dict(current=sum(bool(n['adopted_version_id']) for n in counted),total=len(counted)))
            pending=[n for n in rows if not n['adopted_version_id'] and n['decision']!='text_only']
            if not pending and not active:
                imagenotes.verify(self, cid, eid, selected)
                if selected is not None:
                    return self._image_fill_records(cid, [self._need(eid, row['need_key']) for row in rows])
                return self._image_fill_records(cid)
            ready=sorted([n for n in pending if not n['missing'] and n['need_key'] not in tried],key=lambda n:({'identity':0,'scene':1}.get(CATEGORIES.get(n['kind']),2),n['sort']))
            if ready or active:
                workers=self._image_parallelism(cid)
                for need in ready[:max(0,workers-len(active))]:
                    key=need['need_key']
                    tried.add(key)
                    if workers==1:
                        outcome=self._image_need_round(cid,need)
                        if outcome:waiting[key]=outcome
                    else:
                        future=pool.submit(self._image_need_round,cid,need,parallel=True)
                        active[future]=key
                if active:
                    done,_=wait(active,return_when=FIRST_COMPLETED)
                    for future in done:
                        key=active.pop(future)
                        outcome=future.result()
                        if outcome:waiting[key]=outcome
                continue
            # All independent work has been attempted. Never turn a live request into a failure.
            for need in pending:
                waiting.setdefault(need['need_key'],dict(reason='素材依赖尚未满足：'+'、'.join(need['missing']),running=False))
            self._continuous_cursor(cid,waits=waiting)
            for key,w in waiting.items():
                if not w['running']:continue
                state=self._image_state(cid,key)
                if state.get('pendingBatch') or state.get('parkedQueue'):continue
                # No request can wake this worker; use a bounded transient retry.
                w.update(running=False,kind='transient',role='image',reason='生图通道未登记可追踪的请求：'+w['reason'])
            if any(w['running'] for w in waiting.values()):return False
            progressed=False
            for need in pending:
                key=need['need_key'];state=self._image_state(cid,key)
                if key in held or waiting[key].get('kind') or state.get('pendingBatch') or state.get('parkedQueue') or state.get('executionFailure'):continue  # preserve external failures
                try:
                    if self._material_bottleneck(cid,need,waiting[key]):
                        waiting.pop(key,None);tried.discard(key);progressed=True;break
                except MaterialWait as exc:
                    waiting[key]=exc.waiting()
            if progressed:continue
            self._continuous_cursor(cid,waits=waiting)
            # 实测 143：停下原因逐项写明条目名，并记下候选，卡片可直接跳到这一项。
            stopped=[]
            for n in pending:
                text=self._image_state(cid,n['need_key']).get('directorText') or waiting[n['need_key']]['reason']
                stopped.append(dict(**{k:waiting[n['need_key']].get(k) for k in ('kind','provider','role','batchIds','resetsAt','model','effort','promptRun') if k in waiting[n['need_key']]},key=n['need_key'],title=n['title'],reason=text,candidates=self._image_state(cid,n['need_key']).get('rankedCandidates') or list(n.get('candidates') or [])))
            self._continuous_cursor(cid,stoppedNeeds=stopped)
            reasons=[f"{x['title']}：{x['reason']}" for x in stopped]
            blocks=[self._recovery_block('need:'+n['key'],**{k:n.get(k) for k in ('kind','provider','role','batchIds','resetsAt','model','effort') if k in n}) for n in stopped if n.get('kind')]
            if not blocks and any('promptRun' in n for n in stopped):
                # No paid order exists for this card. Releasing the same complete
                # checklist again cannot approve it. Preserve all independent work.
                from .continuous import Halt
                self._continuous_checkpoint(cid)
                self._continuous_update(cid, state='failed', choice=None,
                    reason='以下素材未取得通过的出图全文，未发送，已保留其他素材：'+'；'.join(dict.fromkeys(reasons)))
                raise Halt()
            self._continuous_problem(cid,'；'.join(dict.fromkeys(reasons)),blocks=blocks)

    def _material_bottleneck(self,cid,need,wait):
        eid=need['episode_id'];key=need['need_key'];state=self._image_state(cid,key)
        reason=wait.get('reason','') if isinstance(wait,dict) else str(wait)
        # The scheduler handles live requests before considering a local fallback.
        if need.get('missing') or state.get('pendingBatch') or (isinstance(wait,dict) and wait.get('running')):
            return False
        if not need['image_prompt'] and not state.get('inputFilled'):
            prompt='生成'+need['title']+'的制作参考图。'+(need.get('description') or '')
            self.set_asset_need(eid,key,need['revision'],'edit_prompt',f'{cid}:fill:{key}:{state.get("epoch",0)}',prompt=prompt)
            self._image_state(cid,key,inputFilled=True)
            return True
        self._material_issue(cid,need,text=reason,state='missing')
        return False

    def _director_adopted(self,eid,key,vid):
        with connect(self.db_path) as db:
            need = db.execute("SELECT adopted_by,revision FROM asset_need WHERE episode_id=? AND need_key=? AND adopted_version_id=?",
                              (eid,key,vid)).fetchone()
            if need and need['adopted_by']:
                return need['adopted_by'] == 'director'
            if need:
                # Old automatic repairs have an atomic adoption receipt but no choose_image entry.
                payload = [eid, {key:dict(versionId=vid,revision=need['revision']-1)}, False]
                repaired = db.execute("""SELECT 1 FROM continuous_run r JOIN command c
                    ON c.command_id=r.id||':repair-adopt:'||?||':'||?
                    WHERE r.episode_id=? AND c.kind='adopt_asset_needs' AND c.payload_hash=?""",
                    (key,vid,eid,sha256_bytes(canonical(payload)))).fetchone()
                if repaired:
                    return False
            rows=db.execute("SELECT detail FROM ai_decision WHERE episode_id=? AND ref=? AND kind IN ('choose_image','provisional_use')",(eid,vid)).fetchall()
        return not any('userDirection' not in json.loads(r[0] or '{}') for r in rows)

    def _accept_director_adoption(self,cid,need,assessment):
        """导演亲手采用即视为接受这张图的严重问题：记为导演已接受，交付页照常列出，不再停下要求确认。"""
        vid=assessment['versionId']
        detail=dict(assessment=assessment,needKey=need['need_key'],userDirection=dict(stage='closing_manual_revision',instruction='导演在备图工作单采用此图，保留这些问题',critical=assessment['critical']))
        decision=self._continuous_log(cid,'assets','accept_issue',vid,'导演亲手采用，保留未解决问题：'+need['title'],detail)
        issues=[(i['type']+':'+i['where'],i['text']) for i in assessment['critical']] or [('verdict:'+assessment['verdict'],assessment['reason'])]
        self._material_issue(cid,need,assessment,'导演亲手采用，保留：'+assessment['reason'],state='accepted')
        with transaction(self.db_path) as db:
            for issue_key,text in issues:
                db.execute('INSERT OR IGNORE INTO accepted_image_issue VALUES(?,?,?,?,?)',(vid,issue_key,text,decision,self.clock()))

    def _image_fill_records(self,cid,scoped_rows=None):
        eid=self._continuous_record(cid)['episode_id']
        rows=self.asset_worksheet(eid)['rows'] if scoped_rows is None else scoped_rows
        states={state['needKey']:state for state in self.cast_matrix(eid)['roleStates']}
        for need in rows:
            vid=need['adopted_version_id']
            if not vid:continue
            values=[r['body'] for r in self.image_assessments(eid,need['need_key']) if r['version_id']==vid]
            if any(v.get('recordKind')=='observation' and v.get('assessedUse') for v in values):
                with connect(self.db_path) as db:
                    current=self._observation_use(db,eid,need['id'],vid)
                values=[v for v in values if v.get('recordKind')!='observation' or not v.get('assessedUse') or v['assessedUse']==current]
            # Adopted assets are production decisions, including legacy ones.
            # Keep any actual observations; absence is not a new rejection.
            observation=(values[-1].get('observation') or '').strip() if values else ''
            if CATEGORIES.get(need['kind'])=='identity' and need['role_id'] and need['state_id'] in (None,'','default','base'):
                with connect(self.db_path) as db:fixed=bool(db.execute('SELECT 1 FROM fixed_role_asset WHERE episode_id=? AND asset_version_id=?',(eid,vid)).fetchone())
                appearance='' if fixed else need['description'].strip() or observation.split('。')[0]
                with connect(self.db_path) as db:
                    existing=db.execute('SELECT appearance FROM episode_role_baseline WHERE episode_id=? AND role=? AND asset_version_id=?',(eid,need['role_id'],vid)).fetchone()
                try:
                    baseline=dict(appearance=existing['appearance']) if existing else self.set_role_baseline(eid,need['role_id'],vid,appearance,f'{cid}:baseline:{need["role_id"]}:{vid}')
                except Rejected as exc:
                    msg=str(exc)
                    if any(token in msg for token in ('固定角色不匹配现行角色基准', '两个角色不能共用同一张身份原图')):
                        from .continuous import Halt
                        self._continuous_cursor(cid,nextRepair=None,queue=[])
                        self._continuous_update(cid,state='failed',reason=f'角色身份绑定核对未通过（未派发改稿，请核对选图或绑定）：{msg}',choice=None)
                        raise Halt()
                    raise
                appearance=baseline['appearance']
                self._continuous_log(cid,'assets','fill_observation',vid,'采用身份图并登记外观',dict(observation=appearance),once=True)
            state=states.get(need['need_key'])
            if state and not (state['confirmed'] and state.get('imageId')==vid):
                if not observation:
                    checked=self.assess_images(eid,[vid],f'{cid}:observe-state:{need["need_key"]}:{need["revision"]}:{state["designHash"]}:{vid}',need_key=need['need_key'],
                        context=dict(observationOnly=True,instruction='复看这张已采用的状态图，在 observation 写明图中实际可见的角色外观、状态及限制。不重选、不重新出图。'),continuous_id=cid)
                    observation=checked[0]['observation'].strip()
                self.confirm_role_state(eid,state['role'],state['stateId'],state['designHash'],vid,observation,f'{cid}:role-state:{state["designHash"]}:{vid}:{need["revision"]}',need_revision=need['revision'])
                self._continuous_log(cid,'assets','fill_observation',vid,'继承已采用状态图与现有观察',dict(observation=observation))
        if scoped_rows is not None:
            return True
        for lock in self.space_locks(eid):
            if lock['status']!='pending':continue
            candidates=[]
            for need in rows:
                vid=need['adopted_version_id']
                if not vid or CATEGORIES.get(need['kind'])!='scene':continue
                with connect(self.db_path) as db:accepted=bool(db.execute('SELECT 1 FROM accepted_image_issue WHERE asset_version_id=?',(vid,)).fetchone())
                values=[r['body'] for r in self.image_assessments(eid,need['need_key']) if r['version_id']==vid]
                candidates.append(dict(versionId=vid,sceneIds=need['scene_ids'],description=need['description'],assessment=values[-1] if values else None,accepted=accepted,adopted=True))
            instruction='按场次、空间关系及实际看图观察，为空间锁定选择适配的已采用图片。继承已采用用途，不重新评图片质量；缺历史观察不代表错误。只选择能作为本项空间依据的图，不要求图片证明声音或后续动作。无适配图返回 null。reply JSON {"versionId":"候选编号或null","reason":"理由"}。\n'+dumps(dict(lock=lock,candidates=candidates))
            selection=None
            if candidates:
                for _ in range(2):
                    try:
                        answer=json.loads(self._continuous_discuss(cid,'asset_design',instruction))
                        if answer.get('versionId') is not None and answer['versionId'] not in [c['versionId'] for c in candidates]:raise ValueError()
                        if not isinstance(answer.get('reason'),str) or not answer['reason'].strip():raise ValueError()
                        selection=answer;break
                    except (ValueError,TypeError,AttributeError):instruction+='\n请修正回包格式。'
                if selection is None:self._continuous_problem(cid,'空间锁定选图回复格式不合格',stage='space',allow_content_repair=False)
            if selection and selection['versionId']:
                self.confirm_space_item(lock['id'],selection['versionId'],command_id=f'{cid}:lock:{lock["id"]}:{selection["versionId"]}')
                self._continuous_log(cid,'assets','confirm_lock',lock['id'],selection['reason'],dict(versionId=selection['versionId']))
            else:
                cursor=self._continuous_record(cid)['cursor'];supplemented=cursor.get('lockSupplements',[])
                if lock['id'] in supplemented:self._continuous_problem(cid,'补图后仍无适配空间锁定的场景图：'+lock['label'])
                art=self._continuous_art(eid,'asset_design')
                self._continuous_create(cid,'asset_design','保留现有条目，为以下空间锁定补充一张场景图条目，标明剧本场号和需要呈现的空间关系：'+dumps(lock),base=art['adopted_version_id'])
                version=self._continuous_art(eid,'asset_design')['versions'][-1]['id']
                self._continuous_adopt(cid,'asset_design',version)
                self._continuous_cursor(cid,lockSupplements=[*supplemented,lock['id']])
                return self._continuous_images(cid)
        with connect(self.db_path) as db:
            unfinished=db.execute("""SELECT r.id,r.batch_id FROM image_request r JOIN image_batch b ON b.id=r.batch_id
                WHERE b.episode_id=? AND b.state!='cancelled' AND r.state IN ('pending','submitted','unknown')
                AND NOT EXISTS (SELECT 1 FROM image_request replacement WHERE replacement.replaces_id=r.id)
                LIMIT 1""",(eid,)).fetchone()
        if unfinished:self._continuous_problem(cid,'仍有进行中或待核对的图片请求：'+unfinished[0],blocks=[self._recovery_block('run:assets:image','image_wait',role='image',batchIds=[unfinished[1]])])
        unconfirmed=[r for r in self.cast_matrix(eid)['roleStates'] if not r['confirmed'] and not r.get('textOnly')]
        if unconfirmed:raise Conflict('角色状态尚未完成对图：'+'、'.join(r['role']+'/'+r['stateId'] for r in unconfirmed))
        return True

    def _accept_known_image_review_issues(self,cid,version_id,segment,pass_name):
        from .progress_expert import provisional_image_issues
        with connect(self.db_path) as db:
            _,art,entry,_,_=self._segment_material(db,version_id,segment)
            accepted=[dict(r) for ref in entry.get('refs',[]) for r in db.execute('SELECT * FROM accepted_image_issue WHERE asset_version_id=?',(ref['assetVersionId'],))]
            provisional=[r for ref in entry.get('refs',[]) for r in provisional_image_issues(db,art['episode_id'],ref['assetVersionId'])]
        from .materialcontext import usage_clearances
        with connect(self.db_path) as db:usage=usage_clearances(db,art['episode_id'],segment,entry)
        if not accepted and not provisional and not usage:return
        status=self.prompt_review_status(version_id)[segment]
        review=status['coldRead' if pass_name=='cold_read' else 'comparison']
        for issue in review.get('issues',[]):
            if issue.get('waiver_reason'):continue
            instruction='核对独审意见是否与清单中的某一图片问题为同一个问题。仅同一问题可以放行。用户已接受返回 acceptedIssue，AI 暂用返回 provisionalIssue，不得混淆。reply JSON {"acceptedIssue":null或{"assetVersionId":"图片版本","issueKey":"问题键"},"provisionalIssue":null或同样对象,"reason":"依据"}。\n'+dumps(dict(issue=issue,accepted=accepted,provisional=provisional,usage=usage,promptText=entry.get('txt','')))
            instruction+=' 如仅重复 usage 中已核对通过的同一限定用途问题，且正文已落实限制，可返回 usageIssue={assetVersionId,assessmentId,observationId,sourceIssue,quote}，前四项原样引用清单，quote 必须是正文落实限制的准确原句。新矛盾、超出用途或未落实限制不得返回 usageIssue；无对应则全部 null。'
            try:answer=json.loads(self._continuous_discuss(cid,'prompts',instruction,base=version_id))
            except (ValueError,TypeError):
                answer = None
            if not isinstance(answer,dict) or not any(k in answer for k in ('acceptedIssue','provisionalIssue','usageIssue')):
                self._continuous_problem(cid,'已知图片问题核对回复无效，保留原问题重新核对',allow_content_repair=False)
            use=answer.get('usageIssue')
            if isinstance(use,dict):
                try:
                    self.waive_segment_issue(issue['id'],'继承已核对的限定用途：'+str(answer.get('reason','')),f'{cid}:known-use:{issue["id"]}',usage_issue=use)
                except Rejected:pass
                else:
                    self._continuous_log(cid,'prompts','waive_segment',issue['id'],'同一限定用途问题不重复返修',dict(disposition='usage',match=use,judgment=answer))
                    continue
            for field,records in (('acceptedIssue',accepted),('provisionalIssue',provisional)):
                match=answer.get(field)
                if not isinstance(match,dict) or not any((r['asset_version_id'],r['issue_key'])==(match.get('assetVersionId'),match.get('issueKey')) for r in records):continue
                reason='用户已接受的已知问题' if field=='acceptedIssue' else 'AI 暂用的未解决图片问题'
                self.waive_segment_issue(issue['id'],reason,f'{cid}:known-image:{issue["id"]}',**{'accepted_issue' if field=='acceptedIssue' else 'provisional_issue':match})
                self._continuous_log(cid,'prompts','waive_segment',issue['id'],reason,dict(disposition=field,match=match,judgment=answer))
                break

    def _image_feedback(self,cid):
        value=self._continuous_record(cid);feedback=value['cursor'].get('imageFeedback')
        if not feedback:return True
        eid=value['episode_id'];art=self._continuous_art(eid,'asset_design')
        job=self.create_task(eid,'asset_design',feedback['text'],auto_dialogue=True,base_version_id=art['adopted_version_id'],workspace_revision=art['revision'],command_id=feedback['commandId'],files=[(f['name'],self.store.read_blob(f['sha256'])) for f in feedback.get('files',[])])
        self._continuous_execute(cid,job['runId'])
        latest=self._continuous_art(eid,'asset_design')['versions'][-1]
        self._continuous_cursor(cid,imageFeedback=None)
        if latest['id']==art['versions'][-1]['id']:
            rid=self._continuous_record(cid)['cursor']['runId']
            result=json.loads((self.store.run_dir(rid)/'result.json').read_text())
            self._continuous_cursor(cid,imageFeedbackReply=result.get('reply',''))
            return True
        self._continuous_adopt(cid,'asset_design',latest['id'])
        key=feedback['choice']['needKey'];need=self._need(eid,key)
        self.set_asset_need(eid,key,need['revision'],'generate',feedback['commandId']+':generate',prompt=need['image_prompt'])
        state=self._image_state(cid,key)
        self._image_state(cid,key,priorAttempts=[*state.get('priorAttempts',[]),*state['attempts']],attempts=[],epoch=new_id(),assessedRevision=None,keyVisualSupplemented=False,extraRequested=False)
        self._continuous_log(cid,'assets','apply_user_change',key,'按用户原话修订素材并重新评估',dict(instruction=feedback['text'],versionId=latest['id']))
        return True
