"""Writable fields and row IDs of a single manuscript correction."""
import json
from collections import Counter

from . import manuscriptparts, stages
from .errors import Rejected

ROW_FIELDS = {'characters': {'characters':'id'}, 'world': {'rules':'id'},
              'treatment': {'scenes':'id'}, 'script': {'scenes':'id','shootingSegments':'id','breakdown':'sceneId'},
              'acting': {'scenes':'sceneId'}, 'plan': {'shots':'id','segments':'id'}, 'stress': {'issues':'id','options':'issueId','productionNotes':'id'}, 'asset_design': {'assets':'id'},
              'publish': {'cues':'_row'}}
GROUP_ROW_FIELDS = {('stress', 'options')}
STAGES = {'story', 'characters', 'world', 'treatment', 'script', 'stress', 'asset_design', 'acting', 'publish'}
# Direct selections and saved locators use this merge. Expert card batches
# and scene-level review orders have their own progress and acceptance rules.
ROW_RECOVERY = manuscriptparts.EARLY | {"asset_design", "plan"}


class MissingTargets(ValueError):
    """A valid envelope can contain only part of an ordered revision."""

    def __init__(self, message, scope, updates):
        super().__init__(message)
        self.scope, self.updates = scope, updates

    def completed(self, stage, original):
        """Only retain unique, changed rows within the order. Never retain an entire candidate."""
        narrowed, received = {}, {}
        for field, key in ROW_FIELDS.get(stage, {}).items():
            targets = self.scope.get(field)
            rows = self.updates.get(field)
            if not targets or not isinstance(rows, list):
                continue
            base = {str(r[key]): r for r in original.get(field, [])}
            counts = Counter(str(r.get(key, '')) for r in rows if isinstance(r, dict))
            for item in rows:
                if not isinstance(item, dict):
                    continue
                code = str(item.get(key, ''))
                if stage == "asset_design" and field == "assets" and counts[code] != 1:
                    continue
                if code not in targets or code not in base or dict(base[code], **item) == base[code]:
                    continue
                if isinstance(targets, dict):
                    narrowed.setdefault(field, {})[code] = targets[code]
                else:
                    narrowed.setdefault(field, []).append(code)
                received.setdefault(field, []).append(item)
        if received:
            return received, merge(stage, original, narrowed, received)
        return {}, original


def retained_rows(folder, manifest):
    """The receipt for this run and the frozen input of an explicit provider switch."""
    for index in ((3, 2, 1) if manifest.get("correctionLimit") == 2 else (2, 1)):
        path = folder / f'validation-attempt-{index}.json'
        if path.is_file():
            received = json.loads(path.read_bytes()).get('acceptedRows')
            if received:
                return received
    return manifest.get('acceptedRows', {})


def combine_rows(stage, updates, received, scope):
    for field, accepted in received.items():
        key = row_key(stage, field)
        pending = updates.get(field, [])
        if not isinstance(pending, list) or not all(isinstance(r, dict) for r in pending):
            raise ValueError('请只补交未完成的点名条目：' + field)
        locked = {str(r[key]) for r in accepted}
        missing = set(scope.get(field) or ()) - locked
        if len(missing) == len(pending) == 1 and not pending[0].get(key):
            pending[0][key] = next(iter(missing))
        updates[field] = accepted + [r for r in pending if str(r.get(key)) not in locked]


def row_key(stage, field):
    return "_row" if field == "supplements" else ROW_FIELDS[stage][field]


def is_group_row_field(stage, field):
    return (stage, field) in GROUP_ROW_FIELDS


def writing_context(entries):
    """Keep the director's references, instructions and methods without whole manuscripts."""
    roles = {'method','project_method','step_requirements','conversation','cooperation','stage_status','project_settings',
             'stage_form','director_instructions','expert_rules','product_facts','visual_reference','publish_settings'}
    return [entry for entry in entries if entry['role'] in roles
            or entry['role']=='image' and entry['name'].startswith(('开工参考','附件'))
            or entry['role']=='citation' and entry['name'].startswith('随消息附上')
            or entry['role']=='stage_contract' and entry['name'] in ('增强方法适用范围','导演决定落点')]


def catalog(stage, doc):
    row_fields = ROW_FIELDS.get(stage, {})
    if stage in ("script", "plan", "asset_design", "acting", "prompts"):
        row_fields = dict(row_fields, supplements="_row")
    fields = {}
    for field in stages.WRITABLE[stage]:
        if field in row_fields:
            key=row_fields[field]
            if key=='_row':
                rows=doc.get(field,[])
                fields[field]={str(i):str(r.get('subject',r.get('at','')))+' '+str(r.get('statement',r.get('action','')))[:80] for i,r in enumerate(rows,1)} if rows else None
            elif is_group_row_field(stage, field):
                grouped = {}
                for r in doc.get(field, []):
                    if isinstance(r, dict) and key in r:
                        code = str(r[key])
                        grouped.setdefault(code, []).append(str(r.get('proposal') or r.get('repairScope') or '')[:60])
                fields[field] = {code: f"{len(items)} 项：{'；'.join(items)}"[:100] for code, items in grouped.items()} if grouped else None
            else:
                fields[field]={str(r[key]):r.get('heading') or r.get('name') or r.get('title') or str(r.get('rule',''))[:80]
                               for r in doc.get(field,[]) if isinstance(r,dict) and key in r}
        elif field not in ('productionNoteResponses','decisionNotes','supplements'):
            fields[field]=None
    if stage == 'publish':
        if doc.get('platforms'):
            from .publishreview import platform_fields
            fields['platforms'] = {k: str(v)[:100] for k, v in platform_fields(doc).items()}
        if doc.get('extraFields'):
            fields['extraFields'] = {k: str(v)[:100] for k, v in doc['extraFields'].items()}
    return fields


def explicit_scope(instruction,fields):
    """Unambiguous field-only commands do not require an expert lookup."""
    import re
    aliases={'标题':'title','梗概':'synopsis','备注':'notes','简介':'body'}
    command=instruction.splitlines()[0].strip().rstrip('。')
    name=re.fullmatch(r'(?:请)?(?:仅|只)(?:修订|修改|调整|改)([a-zA-Z_]+|标题|梗概|备注|简介)',command)
    if name:
        key=aliases.get(name[1],name[1])
        if key in fields and fields[key] is None:return {key:None}


NON_BODY_REGISTRATION_KEYS = {'productionNoteResponses', 'decisionNotes'}


def normalize_scope(scope, fields):
    """Drop non-body registration keys and unselected empty row fields when valid targets exist."""
    if not isinstance(scope, dict):
        return scope
    trimmed = {}
    for k, v in scope.items():
        if k in NON_BODY_REGISTRATION_KEYS:
            continue
        if k in fields and fields[k] is not None and (v == [] or v is None):
            continue
        if k in fields and fields[k] is None and (v == [] or v == {} or v is False):
            continue
        trimmed[k] = v
    return trimmed if trimmed and trimmed.keys() <= fields.keys() else scope


def strip_non_body_keys(scope, fields):
    """Drop non-body registration keys and unselected empty fields when valid writable fields are present."""
    return normalize_scope(scope, fields)


def validate(scope, fields):
    scope = normalize_scope(scope, fields)
    if not isinstance(scope, dict) or not scope or not scope.keys() <= fields.keys():
        return ['须点名本阶段的可写字段']
    for field, ids in scope.items():
        if field=='assets' and ids=={'add':'scene'}:
            continue
        if field == 'synopsis' and isinstance(ids, dict) and set(ids) == {'paragraphs'}:
            numbers = ids['paragraphs']
            if isinstance(numbers, list) and numbers and all(isinstance(i, str) and i.isdigit() for i in numbers):
                continue
        if field == 'characters' and isinstance(ids, dict) and ids and fields[field] and all(
                i in fields[field] and isinstance(keys, list) and keys and all(
                    isinstance(k, str) and k in manuscriptparts.CHARACTER_FIELDS for k in keys)
                for i, keys in ids.items()):
            continue
        if fields[field] is None and ids is None:
            continue
        if (fields[field] is None or not isinstance(ids,list) or not ids
                or any(not isinstance(key,str) or key not in fields[field] for key in ids)):
            return ['须点名当前稿中实际涉及的条目：'+field]
    return []


def selected(stage, doc, scope):
    fields = catalog(stage, doc)
    scope = normalize_scope(scope, fields)
    errors=validate(scope, fields)
    if errors:
        raise Rejected('；'.join(errors))
    result={}
    for field, ids in scope.items():
        if ids=={'add':'scene'}:
            result[field]={'add':'scene','reservedIds':list(fields[field])}
        elif ids is None:
            result[field]=doc.get(field)
        elif stage == 'story' and field == 'synopsis':
            target = manuscriptparts.refine(stage, doc, scope)[field]
            result[field] = manuscriptparts.fragment(doc[field], target['paragraphs'])
        elif stage == 'characters' and field == 'characters' and isinstance(ids, dict):
            result[field] = [{k: v for k, v in r.items() if k == 'id' or k in ids[str(r['id'])]}
                             for r in doc[field] if str(r['id']) in ids]
        elif stage == 'publish' and field == 'platforms':
            from .publishreview import selected_columns
            result[field] = selected_columns(doc, ids)
        elif stage == 'publish' and field == 'extraFields':
            result[field] = {key: doc[field][key] for key in ids}
        else:
            key=row_key(stage,field)
            if key=='_row':
                result[field]=[dict(r,_row=str(i)) for i,r in enumerate(doc[field],1) if str(i) in ids]
            else:
                result[field]=[r for r in doc[field] if str(r[key]) in ids]
    return result


def progress(stage, old, new, scope):
    """Show each target to the existing expert, including explicitly unchanged items."""
    status = dict(changed=[], unchanged=[], missing=[])
    for field, ids in scope.items():
        if ids is None:
            before, after = {field: old.get(field)}, {field: new[field]} if field in new else {}
        elif field == 'synopsis':
            def values(doc):
                return {f'{field}.{k}': m[0] for k, m in manuscriptparts.paragraphs(doc.get(field)).items()
                        if k in ids['paragraphs']}
            before, after = values(old), values(new)
        else:
            key = row_key(stage, field)
            def values(doc):
                result = {}
                for i, r in enumerate(doc.get(field, []), 1):
                    code = str(i if key == '_row' else r[key])
                    if code in ids:
                        if isinstance(ids, dict):
                            result.update({f'{field}.{code}.{k}': r.get(k) for k in ids[code]})
                        else:
                            result[f'{field}.{code}'] = r
                return result
            before, after = values(old), values(new)
        for item, value in before.items():
            state = 'missing' if item not in after else 'changed' if value != after[item] else 'unchanged'
            status[state].append(item)
    return status


def merge(stage, doc, scope, updates, decision_codes=(), removed=(), *, optional_fields=()):
    scope = normalize_scope(scope, catalog(stage, doc))
    selected(stage,doc,scope)
    removals={}
    for entry in removed:
        field,key=entry['field'],entry['id']
        if not isinstance(scope.get(field),list) or key not in scope[field]:
            raise ValueError('只能移除导演本次点名的条目：'+key)
        removals.setdefault(field,set()).add(key)
    notes=updates.get('decisionNotes',[])
    if stage in ROW_RECOVERY:
        missing = scope.keys() - updates.keys() - removals.keys() - set(optional_fields)
        if missing:
            raise MissingTargets('未收到点名字段：'+'、'.join(sorted(missing)), scope, updates)
        updates = {**{f: [] for f in removals}, **updates}
    if stage == 'publish':
        from . import publishreview
        updates = publishreview.score_fields(updates, scope)
        if not scope.keys() <= updates.keys():
            raise ValueError('未收到点名的发布字段：'+'、'.join(sorted(scope.keys()-updates.keys())))
    updates={k:v for k,v in updates.items() if k in scope}
    if not updates:
        raise ValueError('只提交专家点名的字段')
    merged=dict(doc)
    for field, patch in updates.items():
        if scope[field] is None:
            merged[field]=patch
            continue
        if stage == 'story' and field == 'synopsis':
            ids = manuscriptparts.refine(stage, doc, scope)[field]['paragraphs']
            merged[field] = manuscriptparts.replace(doc[field], ids, patch)
            continue
        if stage == 'publish' and field == 'platforms':
            merged[field] = publishreview.merge_columns(doc, patch, scope[field])
            continue
        if stage == 'publish' and field == 'extraFields':
            if not isinstance(patch, dict) or not set(scope[field]) <= patch.keys():
                raise ValueError('请逐项提交点名的扩展发布字段')
            merged[field] = dict(doc[field], **{k: patch[k] for k in scope[field]})
            continue
        key=row_key(stage,field)
        if scope[field] != {'add':'scene'} and len(scope[field]) == 1 and isinstance(patch,list) and len(patch)==1 and isinstance(patch[0],dict) and key not in patch[0]:
            patch=[dict(patch[0], **{key:next(iter(scope[field]))})]
        if not isinstance(patch,list) or any(not isinstance(r,dict) or key not in r for r in patch):
            raise ValueError('只提交本轮点名的条目')
        if scope[field]=={'add':'scene'}:
            known={r[key] for r in doc[field]}
            new=[r for r in patch if r[key] not in known]
            if len(new)!=1 or new[0].get('kind')!='scene':
                raise ValueError('只可新增一张场景卡')
            merged[field]=[*doc[field],new[0]]
            continue
        if is_group_row_field(stage, field):
            patch = [r for r in patch if str(r[key]) in scope[field]]
            dropped = removals.get(field, set())
            if any(str(r[key]) in dropped for r in patch):
                raise ValueError('已声明移除的条目仍出现在修改稿中')
            if not patch and not dropped:
                raise ValueError('回包未包含点名条目')
            grouped_patch = {}
            for r in patch:
                grouped_patch.setdefault(str(r[key]), []).append(r)
            merged_rows = []
            emitted = set()
            for r in doc[field]:
                code = str(r[key])
                if code in dropped:
                    continue
                if code in grouped_patch:
                    if code not in emitted:
                        merged_rows.extend(grouped_patch[code])
                        emitted.add(code)
                else:
                    merged_rows.append(r)
            for code, items in grouped_patch.items():
                if code not in emitted:
                    merged_rows.extend(items)
            merged[field] = merged_rows
            continue
        patch=[r for r in patch if str(r[key]) in scope[field]]
        dropped=removals.get(field,set())
        if field=='supplements' and updates[field]==[]:
            dropped=set(scope[field])
        if any(str(r[key]) in dropped for r in patch):raise ValueError('已声明移除的条目仍出现在修改稿中')
        if stage in ROW_RECOVERY and field not in optional_fields:
            missing = set(scope[field]) - dropped - {str(r[key]) for r in patch if set(r) - {key}}
            if stage == 'asset_design' and field == 'assets':
                repeated = [k for k, n in Counter(str(r[key]) for r in patch).items() if n > 1]
                if repeated:
                    messages = ['局部修订编号重复：' + '、'.join(repeated)]
                    if missing:
                        messages.append('未收到点名条目：' + '、'.join(sorted(missing)))
                    raise MissingTargets('；'.join(messages), scope, updates)
            if missing:
                raise MissingTargets('未收到点名条目：'+'、'.join(sorted(missing)), scope, updates)
        if not patch and not dropped:raise ValueError('回包未包含点名条目')
        rows={str(r[key]):r for r in patch}
        if len(rows)!=len(patch):
            raise ValueError('局部修订编号重复')
        if stage == 'characters' and field == 'characters' and isinstance(scope[field], dict):
            manuscriptparts.check_character_fields(doc[field], rows, scope[field])
        if stage == 'script' and field == 'shootingSegments':
            for r in doc[field]:
                item = rows.get(str(r[key]), {})
                if 'sceneId' in item and str(item['sceneId']) != str(r.get('sceneId')):
                    raise ValueError("局部修订不能移动其他场次的拍摄段")
        if stage == 'plan' and field == 'shots':
            for r in doc[field]:
                item = rows.get(str(r[key]), {})
                source = r.get('origin') or {}
                if 'origin' in item and isinstance(source, dict) and source.get('scene'):
                    origin = item['origin']
                    if not isinstance(origin, dict) or origin.get('scene', source['scene']) != source['scene']:
                        raise ValueError('局部改镜头不能改变原拍摄段的分场：' + str(r[key]))
                    item['origin'] = dict(source, **origin)
                for name in ('segment', 'order'):
                    if name in item:
                        if name in r:
                            item[name] = r[name]
                        else:
                            item.pop(name)
        if stage == 'publish' and field == 'cues':
            if set(rows) != set(scope[field]):
                raise ValueError('请逐项提交点名的音乐对位')
            for number, row in rows.items():
                old = doc[field][int(number)-1]
                if 'segment' in row and row['segment'] != old.get('segment'):
                    raise ValueError('局部修改不能把音乐对位转移到其他拍摄段')
        if key=='_row':
            merged[field]=[dict(r,**{k:v for k,v in rows.get(str(i),{}).items() if k!='_row'}) for i,r in enumerate(doc[field],1) if str(i) not in dropped]
        else:
            merged[field]=[dict(r,**rows.get(str(r[key]),{})) for r in doc[field] if str(r[key]) not in dropped]
    if stage == 'publish':
        publishreview.sync_aliases(doc, merged, scope)
    if stage == 'asset_design' and 'assets' in updates and merged == doc:
        raise ValueError('未收到点名素材卡的实际修改。出图全文由系统组装，修改画面要求请提交 imagePrompt。')
    if decision_codes and isinstance(notes,list):
        from .decisions import _text_fields
        evidence=list(_text_fields({field:merged[field][len(doc[field]):] if ids=={'add':'scene'} else selected(stage,merged,{field:ids})[field]
                                    for field,ids in scope.items()}))
        local=[n for n in notes if isinstance(n,dict) and n.get('decision') in decision_codes and
               isinstance(n.get('quote'),str) and n['quote'].strip() and any(n['quote'] in t for t in evidence)]
        if local:
            keys={n['decision'] for n in local}
            merged['decisionNotes']=[n for n in doc.get('decisionNotes',[]) if n.get('decision') not in keys]+local
    return merged


def location_catalog(stage, doc, manifest):
    """Apply the same exclusions to new location requests and retained decisions."""
    fields = catalog(stage, doc)
    if stage == 'plan' and manifest.get('excludedPlanSegments'):
        forbidden = set(manifest['excludedPlanSegments'])
        for field, key in (('segments', 'id'), ('shots', 'segment')):
            if fields.get(field):
                for item in doc[field]:
                    if item[key] in forbidden:
                        fields[field].pop(item['id'], None)
    return fields


def locate(wb,run,task,manifest,entries):
    """Locate an unscoped old order or a director's message before a writer sees source text."""
    from .db import connect, dumps
    from .decisions import decision_entries
    from .executors.base import ExecRequest
    from .mediarequests import request_lock, run_call
    from .storage import canonical, write_atomic
    doc=wb._continuous_version(run['base_version_id'])
    fields=location_catalog(task['stage'],doc,manifest)
    work=wb.store.run_dir(run['id'])/'scope'
    work.mkdir(exist_ok=True)
    saved=work/'result.json'
    request=next((e['text'] for e in reversed(entries) if e['role']=='request'),task['goal'])
    with request_lock(work,'manuscript_scope'):
        if saved.is_file():
            receipt=json.loads(saved.read_bytes())
        else:
            slot=wb.episode_expert(task['episode_id'])
            connection=wb.run_connection(slot['provider'],slot.get('model'),slot.get('effort'))
            schema=dict(type='object',required=['scope'],additionalProperties=False,properties=dict(scope=dict(type='string')))
            instruction=('只判断本条请求实际需要改哪一项，不写正文。scope 为 JSON 对象的字符串，只包含实际需要修改的字段'
                         '（未选中的字段不要写入，不要附带空数组或无关字段）：文本字段为 null，'
                         '列表字段列出涉及的真实编号。如果只是提问或讨论，填写空对象。')
            material=dict(request=request,stage=task['stage'],fields=fields)
            for attempt in range(2):
                req=ExecRequest(run['id'],'manuscript_scope','draft',instruction+'\n'+dumps(material),schema,
                                'ephemeral',work,slot.get('model'),slot.get('effort'),connection=connection)
                with connect(wb.db_path) as db:
                    wb._record_dispatch(db,run['id'],slot['provider'],req)
                    db.commit()
                outcome,_=run_call(wb.executors[slot['provider']],req,base_attempt=attempt+1)
                try:
                    scope=json.loads(outcome.structured['scope'])
                    if isinstance(scope,dict) and scope:
                        scope=normalize_scope(scope,fields)
                        scope=manuscriptparts.refine(task['stage'],doc,scope,request)
                    if scope or not (manifest.get('stageDialogue') or {}).get('auto'):
                        errors=validate(scope,fields)
                        if errors:raise ValueError('；'.join(errors))
                    if not isinstance(scope,dict):raise ValueError('范围必须是对象')
                    break
                except (ValueError,TypeError,KeyError) as exc:
                    if attempt:raise Rejected('修改意见未定位到本阶段内容：'+str(exc)) from exc
                    instruction+=' 请按提供的字段及条目编号重新定位。'
            with connect(wb.db_path) as db:
                decisions=decision_entries(db,task['episode_id'],task['stage'],set(scope.get('scenes') or []) or None)
            receipt=dict(scope=scope,decisions=decisions)
            write_atomic(saved,canonical(receipt))
    if not receipt['scope']:
        return entries
    if task['stage'] == 'plan' and validate(receipt['scope'], fields):
        raise Rejected('分镜定位不在本次改稿范围')
    subset=selected(task['stage'],doc,manuscriptparts.refine(task['stage'],doc,receipt['scope'],request))
    return [*writing_context(entries),*receipt['decisions'],dict(role='local_material',name='当前稿点名内容',text=dumps(subset)),
            dict(role='request',name='本轮修改',text=request)]
