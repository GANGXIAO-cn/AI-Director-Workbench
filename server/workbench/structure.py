"""Deterministic intake of writer-owned content. Never infer an editorial choice."""
import json
import re
from collections import Counter

# These keys are local to a new document. Revision keys must continue to
# identify a row of the frozen base, never a row at the same array position.
NEW_ROWS = {
    'characters': {'characters':'role-'},
    'world': {'rules':'W'},
    'treatment': {'scenes':'S'},
    'script': {'scenes':'S','shootingSegments':'seg-'},
    'stress': {'issues':'I','productionNotes':'P'},
    'asset_design': {'assets':'A'},
}
LIBRARY_NAME = re.compile(r'(?<![A-Za-z0-9_@.-])[A-Za-z0-9_-]+@[A-Za-z0-9_-]+(?![A-Za-z0-9_@.-])')


def rows(value):
    return [r for r in value if isinstance(r,dict)] if isinstance(value,list) else []


def fill_ids(items, prefix):
    used = {r['id'].strip() for r in items if isinstance(r.get('id'),str)}
    for i, r in enumerate(items, 1):
        key = r.get('id')
        if isinstance(key,str):
            key = r['id'] = key.strip()
        if key not in (None,''):
            continue
        n = i
        while f'{prefix}{n:02d}' in used:
            n += 1
        r['id'] = f'{prefix}{n:02d}'
        used.add(r['id'])


def cast_table(text):
    """Only normalize the role column. Preserve every other cell verbatim."""
    if not isinstance(text,str):
        return text
    lines = text.splitlines(keepends=True)
    column = None
    seen = set()
    result = []
    for line in lines:
        cells = re.split(r'(?<!\\)\|',line)
        names = [x.strip() for x in cells]
        if '角色ID' in names:
            column = names.index('角色ID')
        elif column is not None and line.lstrip().startswith('|') and column < len(cells):
            key = names[column]
            normalized = key.lower().replace('_','-')
            if re.fullmatch('[a-z][a-z0-9-]*',normalized):
                if normalized in seen:
                    return text
                seen.add(normalized)
                cells[column] = cells[column].replace(key,normalized)
        result.append('|'.join(cells))
    return ''.join(result)


def bind_script_sources(fields, base):
    """Use the full scene set, even when only one scene is being revised."""
    scenes = {r['id']: r for group in (base, fields) for r in rows(group.get('scenes'))
              if isinstance(r.get('id'), str) and r['id']}
    actions = {sid: ''.join(r['action'].split()) for sid, r in scenes.items()
               if isinstance(r.get('action'), str)}
    prior = {r['id']: r['sceneId'] for r in rows(base.get('shootingSegments'))
             if isinstance(r.get('id'), str) and isinstance(r.get('sceneId'), str) and r['sceneId'] in scenes}
    for field, source in (('breakdown', 'sourceQuote'), ('shootingSegments', 'action')):
        for item in rows(fields.get(field)):
            if field == 'shootingSegments' and isinstance(item.get('id'), str) and item['id'] in prior:
                item['sceneId'] = prior[item['id']]
                continue
            text = item.get(source)
            quote = ''.join(text.split()) if isinstance(text, str) else ''
            matches = [sid for sid, action in actions.items() if quote and quote in action]
            if len(matches) == 1:
                item['sceneId'] = matches[0]
            elif field == 'shootingSegments' and len(scenes) == 1:
                item['sceneId'] = next(iter(scenes))


def bind_single_scene(fields, script):
    """A new report on a single-scene script needs no scene-selection task."""
    scenes = rows(script.get('scenes'))
    if len(scenes) != 1 or not scenes[0].get('id'):
        return
    for item in rows(fields.get('productionNotes')) + rows(fields.get('issues')):
        if item.get('sceneIds') != []:
            item['sceneIds'] = [scenes[0]['id']]


def normalize_draft(stage, fields, base, manifest):
    """Work on freshly decoded changes only, before the normal gates and merge."""
    if stage == 'asset_design':
        # The review preview contains system additions. It is never an authored prompt.
        for card in rows(fields.get('assets')):
            card.pop('full', None)
    if stage == 'story' and 'cast' in fields:
        fields['cast'] = cast_table(fields['cast'])
    for item in rows(fields.get('supplements')):
        subject = item.get('subject')
        if isinstance(subject,str) and subject.count('.')==1:
            item['subject'] = re.sub(r'\s+', '', subject)
    local = manifest.get('localEdit') or {}
    if base:
        from .manuscriptscope import ROW_FIELDS
        scope = dict(manifest.get('manuscriptScope') or {})
        if manifest.get('repairSceneIds'):
            scope['scenes'] = manifest['repairSceneIds']
        for field,key in ROW_FIELDS.get(stage,{}).items():
            targets = scope.get(field)
            submitted = rows(fields.get(field))
            if isinstance(targets,list) and len(targets)==1 and len(submitted)==1:
                bind_unique(submitted,key,targets)
        if local.get('field')=='productionNoteResponses' and local.get('id'):
            submitted = rows(fields.get('productionNoteResponses'))
            if len(submitted)==1:
                bind_unique(submitted,'id',[local['id']])
    for field,prefix in NEW_ROWS.get(stage,{}).items():
        items = rows(fields.get(field))
        if not base:
            if field == 'characters':
                for item in items:
                    name = item.get('name')
                    if not item.get('id') and isinstance(name, str) and re.fullmatch('[A-Za-z][A-Za-z0-9-]*',name.strip()):
                        item['id'] = name.strip().lower()
            if field in ('rules','shootingSegments') and not fields.get('decisionNotes'):
                # These new rows have no external references yet.
                seen = set()
                for item in items:
                    key = item.get('id')
                    if isinstance(key, str):
                        if key.strip() in seen:
                            item.pop('id')
                        seen.add(key.strip())
            fill_ids(items,prefix)
        elif len(items)==1 and not items[0].get('id') and local.get('field')==field and local.get('id'):
            items[0]['id'] = local['id']
        if field=='shootingSegments' and not base:
            for position,item in enumerate(items,1):
                item['order'] = position
    if stage == 'script':
        bind_script_sources(fields, base)
    if stage=='stress':
        issues = rows(fields.get('issues'))
        if len(issues)==1 and issues[0].get('id') and not base:
            for option in rows(fields.get('options')):
                if not option.get('issueId'):
                    option['issueId'] = issues[0]['id']
    if stage=='plan' and not base:
        segments = rows(fields.get('segments'))
        shots = rows(fields.get('shots'))
        if len(segments)==1 and segments[0].get('id'):
            bind_unique(shots,'segment',[segments[0]['id']])
        fill_ids(shots,'shot-')
        for group in (segments,shots):
            for index,item in enumerate(group,1):
                if item.get('order') in (None,''):
                    item['order'] = index
    if stage=='plan':
        for field, scope in [('shots','planShotFields'), ('segments','planSegmentFields')]:
            if len(rows(fields.get(field))) == 1:
                bind_unique(fields.get(field), 'id', manifest.get(scope) or {})
    if stage=='plan' and local.get('field')=='shots':
        for field in ('shots','segments'):
            targets = [r['id'] for r in rows(base.get(field)) if r.get('id') in local.get('whereIds',[])]
            submitted = rows(fields.get(field))
            if len(targets)==len(submitted)==1 and not submitted[0].get('id'):
                submitted[0]['id'] = targets[0]


def inventory_for_writer(inventory):
    # Replace internal database keys with unique, scoped selection labels.
    library = rows(inventory.setdefault('library', []))
    names = [r['usage'].partition(' · ')[0] if r.get('usage') else '' for r in library]
    counts = Counter(names)
    for i,(item,name) in enumerate(zip(library,names),1):
        item['libraryRef'] = name if counts[name]==1 and LIBRARY_NAME.fullmatch(name) else f'library:{i}'
    return inventory


def bind_library(db, wb, run, manifest, items, *, check=None):
    from .assetintake import issue
    from .worksheet import CATEGORIES
    candidates = [x for x in rows(items) if x.get('libraryRef') or x.get('libraryEntryId') or
                  (x.get('evidenceStatus')=='candidate' and not x.get('imagePrompt')
                   and not x.get('productCode') and not x.get('sourceVersionIds'))]
    if not candidates:
        return
    if not manifest and 'manifest_relpath' in run.keys() and run['manifest_relpath']:
        manifest,_ = wb.store.load_manifest(run['manifest_relpath'])
    frozen = next((i for i in manifest.get('inputs',[]) if i['role']=='asset_inventory'),None)
    if not frozen:
        return
    library = inventory_for_writer(json.loads(wb.store.read_blob(frozen['sha256'])))['library']
    by_ref = {r['libraryRef']:r for r in library}

    def invalid(item, reason):
        message = reason + '：' + str(item.get('id'))
        if check is None:
            raise ValueError(message)
        issue(check, message, [item.get("id")], ["libraryRef"])

    for item in candidates:
        explicit = item.get('libraryEntryId')
        ref = item.get('libraryRef')
        if not ref and explicit and any(r.get('libraryEntryId') == explicit for r in library):
            continue  # The description may mention a different reference for comparison.
        if not ref:
            refs = set(LIBRARY_NAME.findall(str(item.get('description') or '')))
            if len(refs)==1:
                ref = refs.pop()
        if not isinstance(ref,str) or ref.strip() not in by_ref:
            if item.get('libraryRef'):
                invalid(item, '素材未在本次复用清单中唯一定位')
            continue
        source = by_ref[ref.strip()]
        category = CATEGORIES.get(str(item.get('kind')))
        if source['category']!=category and not (category=='state' and source['category']=='costume'):
            invalid(item, '复用原图类别与素材不符')
            continue
        if explicit and explicit!=source['libraryEntryId']:
            if not isinstance(explicit, str) or db.execute('SELECT 1 FROM library_entry WHERE id=?',(explicit,)).fetchone():
                invalid(item, '素材所选原图与复用标记冲突')
                continue
        item['libraryEntryId'] = source['libraryEntryId']
        item.pop('libraryRef',None)


def segment_entry(value, sid):
    """Only unwrap a unique submission bound to the requested segment."""
    if isinstance(value,dict):
        matches = [entry for key,entry in value.items() if str(key).strip()==sid]
        if len(matches)>1:
            raise ValueError('当前段重复提交 '+sid)
        if matches:
            value=matches[0]
    if isinstance(value,list) and len(value)==1:
        value=value[0]
    if not isinstance(value,dict) or any(
            str(value[k]).strip() not in ('',sid) for k in ('id','segment','segmentId') if k in value):
        raise ValueError('提示词不属于当前唯一目标段 '+sid)
    if not any(k in value for k in ('txt','draft','authoredBlocks','blocks','sound','refs','prompt_format')):
        raise ValueError('缺少本段提示词内容 '+sid)
    return {sid:{k:v for k,v in value.items() if k not in ('id','segment','segmentId')}}


def bind_unique(records, key, targets):
    """An explicit target always wins over a default, even if it will fail validation."""
    targets = set(targets)
    for item in rows(records):
        value = item.get(key)
        if isinstance(value, str):
            value = item[key] = value.strip()
        if value in (None, '') and len(targets) == 1:
            item[key] = next(iter(targets))


def bind_windows(records, windows):
    windows = [w for w in rows(windows) if w.get('segment') and w.get('at')]
    if not windows:
        return
    for item in rows(records):
        bind_unique([item], 'segment', [w['segment'] for w in windows])
        sid, at = item.get('segment'), item.get('at')
        if sid and not at:
            matches = [w['at'] for w in windows if w['segment']==sid]
            if len(matches)==1:
                item['at'] = matches[0]
        elif at and not sid:
            matches = [w['segment'] for w in windows if w['at']==at]
            if len(matches)==1:
                item['segment'] = matches[0]


def bind_decisions(slots, decisions):
    from copy import deepcopy
    result = deepcopy(decisions)
    items = rows(result)
    selected = set()
    missing = []
    for item in items:
        bind_unique([item], 'target', [])
        target = item.get('target')
        if target in ('', None):
            missing.append(item)
        elif isinstance(target, str):
            selected.add(target)
        for dep in rows(item.get('dependencies')):
            bind_unique([dep], 'source', [])
            slot = dep.get('slot')
            if isinstance(slot, str) and re.fullmatch(r'[0-9]{1,6}',slot.strip()):
                dep['slot'] = int(slot)
            shots = dep.get('shots')
            if isinstance(shots, str) and shots.strip():
                dep['shots'] = [shots.strip()]
            elif isinstance(shots, list):
                dep['shots'] = [s.strip() if isinstance(s,str) else s for s in shots]
    if len(missing)==1 and len(items)==len(result)==len(slots) and len(selected)==len(slots)-1 and selected <= set(slots):
        bind_unique(missing, 'target', set(slots)-selected)
    return result


def complete_reply(raw, kind, writable):
    """Only recover a complete response. The caller still checks every business field."""
    from .formatrepair import extract_complete_json, has_complete_content
    payload = extract_complete_json(raw)
    if not payload:
        return None
    if list(payload)==['result'] and isinstance(payload['result'], dict):
        payload = payload['result']
    if payload.get('kind',kind) != kind:
        return None
    if kind=='review':
        if not has_complete_content(payload,kind='review'):
            return None
        payload.pop('pass_',None)  # The actual review pass belongs to the request.
        return payload
    if isinstance(payload.get('changes'),list) and payload['changes']:
        return payload
    if isinstance(payload.get('fields'),dict) or any(key in payload for key in writable):
        return payload
    return None


def bind_edit_shots(edits, targets):
    for item in rows(edits):
        value = item.get('shot')
        if isinstance(value,str) and re.fullmatch(r'[0-9]{1,6}',value.strip()):
            item['shot'] = int(value)
        elif value in (None,'') and len(targets)==1:
            item['shot'] = next(iter(targets))


def inherit_scenes(submitted, upstream):
    """Inherit an exact heading only when both manuscripts have a single match."""
    scenes = rows(submitted)
    original = rows(upstream)
    for item in scenes:
        heading = item.get('heading')
        if item.get('id') or not heading:
            continue
        if sum(s.get('heading')==heading for s in scenes) != 1:
            continue
        matches = [s['id'] for s in original if s.get('heading')==heading and s.get('id')]
        if len(matches)==1 and not any(s.get('id')==matches[0] for s in scenes):
            item['id'] = matches[0]
