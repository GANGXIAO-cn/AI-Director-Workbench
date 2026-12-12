"""Version-bound production-note assignments for continuous 07–09 adoption."""
import json

from .storage import canonical, sha256_bytes
from . import noteitems

STAGES=('asset_design','acting','plan','prompts')

MODEL_BOUNDARY = (
    '制作提醒的报告版本关联由工作台自动保存和校验，内部字段 reportVersionId、reportVersionIds 不属于创作正文，'
    '已从本次模型材料的结构化数据中隐藏。写稿人不填写、不修改这些字段；独审和专家不因其存在、缺省或自动回填要求返修。'
    '历史备注或返修要求中提到删除这些内部字段，只表示作者交稿不携带它们，不表示工作台须删除内部关联；'
    '写稿只交实际成果。提醒的分工、登记和引文由工作台保管，不得为补登记退回正文。真实内容问题仍按本阶段权限处理。'
)


def model_value(value):
    """A copy for model context only; persisted provenance and validation stay intact."""
    if isinstance(value, dict):
        return {k: model_value(v) for k, v in value.items() if k not in ('reportVersionId', 'reportVersionIds', 'sourceNoteId')}
    if isinstance(value, list):
        return [model_value(v) for v in value]
    return value


def model_entries(entries):
    """Project JSON at the shared API/native prompt boundary, including frozen old runs.

    Never parse or rewrite prose. Instructions mentioning the fields are handled
    by the explicit ownership contract, not by keyword-based semantic decisions.
    """
    assigned_notes = None
    for entry in entries:
        if entry.get('role') == 'production_note_assignments' and isinstance(entry.get('text'), str):
            try:
                parsed = json.loads(entry['text'])
            except ValueError:
                pass
            else:
                if isinstance(parsed, dict) and isinstance(parsed.get('notes'), list):
                    assigned_notes = handoff_value(parsed['notes'])
                    break
    result = []
    relevant = False
    for entry in entries:
        if entry.get('role')=='stage_contract' and entry.get('name')=='制作提醒回应契约':
            entry=dict(entry,name='本阶段制作要求',text=CONTRACT)
        text = entry.get('text')
        if entry.get('role') == 'asset_inventory' and isinstance(text, str):
            from .structure import inventory_for_writer
            inventory = inventory_for_writer(json.loads(text))
            for row in inventory['library']:
                row.pop('libraryEntryId', None)
            text = json.dumps(inventory, ensure_ascii=False)
            entry = dict(entry, text=text)
        if entry.get('role') == 'production_notes' and assigned_notes is not None and isinstance(text, str):
            try:
                raw_notes = json.loads(text)
            except ValueError:
                pass
            else:
                if isinstance(raw_notes, list) and handoff_value(raw_notes) == assigned_notes:
                    relevant = True
                    continue
        if isinstance(text, str) and any(k in text for k in ('productionNoteResponses', 'reportVersionId')):
            relevant = True
            try:
                value = json.loads(text)
            except ValueError:
                pass
            else:
                projected = model_value(value)
                if projected != value:
                    entry = dict(entry, text=json.dumps(projected, ensure_ascii=False))
        result.append(entry)
    return result, relevant

def contains_quote(text, quote):
    """Ignore typography and repeated whitespace, preserving word/number boundaries."""
    if not isinstance(text,str) or not isinstance(quote,str) or not quote.strip():return False
    if quote in text:return True
    mapping=str.maketrans({'“':'"','”':'"','‘':"'",'’':"'"})
    return ' '.join(quote.translate(mapping).split()) in ' '.join(text.translate(mapping).split())


def handoff_value(value):
    """Ignore typographic quotation changes, retaining all words and identifiers."""
    if isinstance(value,str):return value.translate(str.maketrans({'“':'"','”':'"','‘':'"','’':'"'}))
    if isinstance(value,list):return [handoff_value(v) for v in value]
    if isinstance(value,dict):return {k:handoff_value(v) for k,v in value.items()}
    return value

def note_identity(note):
    """Only the display number and the order of scene references are incidental."""
    body = {k:v for k,v in note.items() if k != 'id'}
    if isinstance(body.get('sceneIds'), list) and all(isinstance(s,str) for s in body['sceneIds']):
        body['sceneIds'] = sorted(body['sceneIds'])
    return handoff_value(body)


def _links(prior, current):
    """Map an old number only when the source and target are both unambiguous."""
    def groups(notes):
        index = {}
        for n in notes if isinstance(notes, list) else ():
            if isinstance(n,dict) and isinstance(n.get('id'),str):
                index.setdefault(canonical(note_identity(n)), []).append(n['id'])
        return index
    old, new = groups(prior), groups(current)
    links = {}
    for body, keys in old.items():
        targets = new.get(body, [])
        if len(keys) == len(targets) == 1:
            links[keys[0]] = targets[0]
        else:
            links.update((k,k) for k in set(keys).intersection(targets))
    return links


def same_handoff(before,after):
    if handoff_value(before.get('supplements')) != handoff_value(after.get('supplements')):
        return False
    old, new = before.get('productionNotes',[]), after.get('productionNotes',[])
    return isinstance(old,list) and isinstance(new,list) and len(old) == len(new) == len(_links(old,new))


def _report_links(db, current, notes):
    """Retain the original note for pre-upgrade receipts hashed with its display number."""
    links, equivalent = {}, []
    sources = {n['id']:[] for n in notes}
    for row in db.execute('SELECT id,content FROM version WHERE artifact_id=(SELECT artifact_id FROM version WHERE id=?)',
                          (current,)):
        old = json.loads(row['content']).get('productionNotes', [])
        match = links[row['id']] = _links(old, notes)
        if isinstance(old,list) and len(old) == len(notes) == len(match):
            equivalent.append(row['id'])
        for n in old if isinstance(old,list) else ():
            if isinstance(n,dict) and isinstance(n.get('id'),str) and n['id'] in match:
                sources[match[n['id']]].append(n)
    return links, equivalent, sources


def _project(doc, links):
    """Keep the original report/number pair. Never write a renumbered copy of a manuscript."""
    rows = doc.get('productionNoteResponses')
    if not isinstance(rows, list) or not rows:
        return doc
    result = []
    for r in rows:
        if isinstance(r,dict) and isinstance(r.get('reportVersionId'),str):
            match = links.get(r['reportVersionId'], {})
            old = r.get('sourceNoteId', r.get('id'))
            if isinstance(old,str) and old in match and r.get('id') != match[old]:
                r = dict(r, id=match[old], sourceNoteId=old)
            elif isinstance(old,str) and old not in match and r.get('id') in match.values():
                # A different, surviving requirement now occupies this retired number.
                continue
        result.append(r)
    return dict(doc, productionNoteResponses=result)
CONTRACT='按本阶段适用的制作提醒写实际内容，保留已采用剧情。无需填表、分配后续任务或声明核验通过。'
RECORD_CONTRACT='''productionNoteResponses 为数组。每项填写提醒编号 id、owner 和 status。报告版本由工作台关联。07必须覆盖全部提醒：本阶段落实时 owner=asset_design,status=applied,whereIds=本稿条目编号数组；清单已写明但须看实图才能判定时 owner=asset_design,status=pending，whereIds 列需要对照的素材卡，reason 写明待验关系。只核对明显可见的穿帮；没有尺寸或画面无法证实的关系由专家根据现有素材作取舍，不要求补图证明；交给后续阶段则 status=assigned,owner=plan/prompts,reason=非空理由。后续阶段只回应本阶段负责的提醒：落实用 applied 和本稿场次/镜头/段号数组 whereIds，reason 写具体落实说明；不能落实用 reassign，owner只能为更后阶段并写 reason。prompts 仅负责文字表达、素材标签与组装要求，不能接收素材质量、空间制作或动作可行性事项。负责人依实际职责确定，不能为消除缺项不断向后转交。prompts 不可再转交。不得借制作提醒改动已采用剧情。'''


def effective_design(db, eid, vid, doc, *, links=None):
    """Project legacy receipts without editing an adopted or historical draft."""
    from . import assetnoteexpert
    if links is None:
        report, notes = assetnoteexpert._report(db,eid)
        links = _report_links(db,report,notes)[0] if report and doc.get('productionNoteResponses') else {}
    recovered = noteitems.recover_design(db, eid, vid, doc, links=links)
    return assetnoteexpert.with_assignments(db,eid,vid,_project(recovered, links))


def visual_signature(material):
    # Display numbering and check-list order do not change what was inspected.
    note = {k:v for k,v in material['note'].items() if k != 'id' or material.get('sameSourceText')}
    if note.get('sceneIds'):note['sceneIds']=sorted(note['sceneIds'])
    cards = [dict(r,card={k:v for k,v in r['card'].items() if k not in ('title','name','evidenceStatus')})
             for r in sorted(material['cards'], key=lambda r:r['card']['id'])]
    for entry in cards:
        if entry['card'].get('sceneIds'):
            entry['card']['sceneIds']=sorted(entry['card']['sceneIds'])
    return sha256_bytes(canonical(dict(material, note=note, cards=cards)))


def expert_visual_decision(db, eid, signature):
    """Only reuse expert evidence for the same physical scope and adopted versions."""
    return db.execute("""SELECT ref,reason,detail FROM ai_decision
        WHERE episode_id=? AND kind='fill_observation' AND reverted_at IS NULL
        AND json_extract(detail,'$.recordKind') IN ('verified_image_note','image_note_disposition')
        AND json_extract(detail,'$.visualSignature')=? ORDER BY rowid DESC LIMIT 1""",
        (eid, signature)).fetchone()


def image_checks(db, eid, design, notes, report_ids, *, source_notes=None):
    """Bind a visual reminder to its exact requirement, cards and currently selected images."""
    pending = [r for r in noteitems.distinct(design.get('productionNoteResponses') or []) if isinstance(r,dict) and r.get('status') == 'pending'
               and r.get('owner') == 'asset_design' and r.get('reportVersionId') in report_ids.get(r.get('id'), [])]
    if not pending:
        return []
    images = {r['need_key']: r['adopted_version_id'] for r in db.execute(
        'SELECT need_key,adopted_version_id FROM asset_need WHERE episode_id=? AND removed=0', (eid,))}
    from .worksheet import locked_board_scenes
    images.update(locked_board_scenes(db,eid))
    cards = {a['id']: a for a in design['assets']}
    sources = {n['id']: n for n in notes}
    history = {r['ref']:r for r in db.execute("""SELECT rowid AS n,ref,reason,detail FROM ai_decision
        WHERE episode_id=? AND kind='fill_observation' AND reverted_at IS NULL
        AND json_extract(detail,'$.recordKind') IN ('verified_image_note','image_note_disposition')
        ORDER BY rowid""", (eid,))}
    previous = None
    checks = []
    for record in pending:
        key = record['id']
        try:
            locations = normalize_where_ids(record)
        except ValueError:
            continue  # Invalid historical records must still reach the normal coverage validator.
        if not set(locations) <= cards.keys():
            continue
        material = dict(note=sources[key], requirement=record.get('reason', ''),
                        cards=[dict(card=cards[k], versionId=images.get(k)) for k in locations])
        if record.get('sceneIds'):
            material['sceneIds']=sorted(record['sceneIds'])
        if sum(1 for n in notes if note_identity(n) == note_identity(sources[key])) > 1:
            material['sameSourceText']=True
        signature = visual_signature(material)
        originals = (source_notes or {}).get(key) or [sources[key]]
        refs = {signature, *(sha256_bytes(canonical(dict(material,note=n))) for n in originals)}
        if history and refs.isdisjoint(history):
            # Old hashes include display titles and card order. Require both an exact
            # old receipt and equivalence to today's actual images and card contents.
            if previous is None:
                previous = [json.loads(r[0]) for r in db.execute("""SELECT v.content FROM version v
                    JOIN artifact a ON a.id=v.artifact_id WHERE a.episode_id=? AND a.stage='asset_design'
                    AND EXISTS(SELECT 1 FROM adoption WHERE version_id=v.id)""", (eid,))]
            for prior in previous:
                old = {c['id']:c for c in prior['assets']}
                if not set(locations) <= old.keys():
                    continue
                orders = {tuple(locations)}
                for r in prior.get('productionNoteResponses') or []:
                    if isinstance(r,dict) and r.get('reason') == material['requirement'] and isinstance(r.get('whereIds'), list):
                        if all(isinstance(k,str) for k in r['whereIds']) and set(r['whereIds']) == set(locations):
                            orders.add(tuple(r['whereIds']))
                for order in orders:
                    prior_check = dict(material,cards=[dict(card=old[k],versionId=images.get(k)) for k in order])
                    if visual_signature(prior_check) == signature:
                        refs.update(sha256_bytes(canonical(dict(prior_check,note=n))) for n in originals)
        decision = max((history[ref] for ref in refs if ref in history), key=lambda r:r['n'], default=None)
        detail = json.loads(decision['detail']) if decision else {}
        reason = decision['reason'] if decision else None
        if not decision:
            from . import assetnoteexpert
            manual = assetnoteexpert.manual_result(db,eid,signature)
            if manual:
                detail, reason = manual['detail'], manual['reason']
        resolved = reason if detail.get('recordKind') in ('verified_image_note','image_note_disposition') else None
        checks.append(dict(id=key, signature=signature, material=material, row=record, detail=detail,
                           resolved=resolved, verified=reason if detail.get('recordKind')=='verified_image_note' else None))
    return checks


def context(db,eid):
    report=db.execute("SELECT v.id,v.content FROM artifact a JOIN version v ON v.id=a.adopted_version_id WHERE a.episode_id=? AND a.stage='stress'",(eid,)).fetchone()
    notes=json.loads(report['content']).get('productionNotes',[]) if report else []
    links, equivalent, sources = _report_links(db,report['id'],notes) if report else ({}, [], {})
    per_note={n['id']:[] for n in notes}
    for rid, match in links.items():
        for key in match.values():
            per_note[key].append(rid)
    stages={}
    for stage in STAGES:
        value=db.execute('SELECT v.content,v.id FROM artifact a JOIN version v ON v.id=a.adopted_version_id WHERE a.episode_id=? AND a.stage=?',(eid,stage)).fetchone()
        stages[stage]=json.loads(value[0]) if value else {}
        if stage=='asset_design' and value and notes:
            stages[stage]=effective_design(db,eid,value['id'],stages[stage],links=links)
        else:
            stages[stage]=_project(stages[stage],links)
    checks = image_checks(db, eid, stages['asset_design'], notes, per_note, source_notes=sources)
    confirmed = {canonical(check['row']): check['resolved'] for check in checks if check['resolved']}
    if confirmed:
        design = stages['asset_design']
        stages['asset_design'] = dict(design, productionNoteResponses=[
            dict(r, status='applied', reason=confirmed[canonical(r)]) if canonical(r) in confirmed else r
            for r in design['productionNoteResponses']])
    return dict(imageChecks=checks, reportVersionId=report['id'] if report else None,reportVersionIds=equivalent,
                equivalentNoteReports=per_note,noteLinks=links,notes=notes,stages=stages)



def current_board_records(db,eid,document):
    """Archive only responses demonstrably inherited from a superseded local 06 report."""
    records=document.get('productionNoteResponses',[])
    if not isinstance(records,list) or not records:
        return records
    basis=context(db,eid)
    current=basis['reportVersionId']
    if not current:
        return records
    known=basis['noteLinks']
    def obsolete(record):
        if not isinstance(record,dict):return False
        prior=record.get('reportVersionId')
        return prior in known and prior!=current and record.get('sourceNoteId',record.get('id')) not in known[prior]
    return [record for record in records if not obsolete(record)]


def identifiers(stage,content):
    field,key={'asset_design':('assets','id'),'acting':('scenes','sceneId'),'plan':('shots','id'),'prompts':('segments',None)}[stage]
    values=content.get(field,{})
    result=set(values) if key is None and isinstance(values,dict) else {v[key] for v in values if isinstance(v,dict) and isinstance(v.get(key),str)} if isinstance(values,list) else set()
    if stage=='plan':result.update(s['id'] for s in content.get('segments',[]) if isinstance(s,dict) and isinstance(s.get('id'),str))
    return result


def normalize_where_ids(item):
    values=item.get('whereIds')
    if values is None and 'whereIds' not in item:
        values=[item['where']] if isinstance(item.get('where'),str) else []
    if not isinstance(values,list) or any(not isinstance(v,str) or not v.strip() for v in values):
        raise ValueError('whereIds 须为编号数组')
    if 'where' in item and values != [item['where']]:raise ValueError('where 与 whereIds 冲突')
    if not values:raise ValueError('whereIds 不能为空')
    if len(set(values))!=len(values):raise ValueError('whereIds 存在重复编号')
    return values


def merge_segment_responses(responses):
    """One applied reminder can be evidenced in several distinct prompt segments."""
    merged, groups = [], {}
    for item in responses:
        if not isinstance(item, dict) or item.get("status") != "applied":
            merged.append(item)
            continue
        key = (item.get("id"), item.get("owner"), item.get("status"), item.get("reportVersionId") or "")
        try:
            locations = normalize_where_ids(item)
        except ValueError:
            merged.append(item)
            continue
        if not all(isinstance(k, str) and k for k in key[:3]):
            merged.append(item)
            continue
        if key not in groups:
            record = dict(item)
            groups[key] = record
            merged.append(record)
            continue
        record = groups[key]
        record["whereIds"] = list(dict.fromkeys(normalize_where_ids(record) + locations))
        record.pop("where", None)
        reasons = [v for v in (record.get("reason"), item.get("reason")) if isinstance(v, str) and v]
        if reasons:
            record["reason"] = "\n".join(dict.fromkeys(reasons))
    return merged


def coverage_status(stage,content,basis,coverage=False):
    content = _project(content, basis.get('noteLinks', {}))
    notes={n['id']:n for n in basis['notes']};report=basis['reportVersionId']
    reports=set(basis.get('reportVersionIds',[report]))
    def current_source(item):
        return item.get('reportVersionId') in basis.get('equivalentNoteReports',{}).get(item.get('id'),reports)
    owners={key:'asset_design' for key in notes};applied=set();problems=[]
    responsibilities={key:set() for key in notes}
    done={key:set() for key in notes}
    pending=set()
    def error(key,code,text):problems.append(dict(id=key,code=code,message=text))
    def locations(item,source_stage,source):
        values=normalize_where_ids(item)
        existing=identifiers(source_stage,source)
        valid=[value for value in values if value in existing]
        if not valid:raise ValueError('whereIds 含不存在的编号：'+'、'.join(sorted(set(values)-existing)))
        return valid
    for prior in STAGES[:STAGES.index(stage)]:
        source=basis['stages'].get(prior,{})
        for item in source.get('productionNoteResponses',[]):
            if not isinstance(item,dict) or not current_source(item) or item.get('id') not in notes:continue
            key=item['id']
            owner='plan' if item.get('owner')=='acting' else item.get('owner')
            if owner not in STAGES:
                continue
            responsibilities[key].add(owner)
            if item.get('status')=='applied' and owner==prior:
                try:locations(item,prior,source)
                except ValueError:continue
                done[key].add(owner)
            elif item.get('status')=='pending':
                pending.add(key)
            elif item.get('status')=='reassign':
                done[key].add(prior)
    for key in notes:
        remaining=responsibilities[key]-done[key]
        if remaining:
            owners[key]=stage if stage in remaining else min(remaining,key=STAGES.index)
        elif done[key] and key not in pending:
            applied.add(key)
    required=set(notes) if stage=='asset_design' else {key for key in notes if stage in responsibilities[key]-done[key]}
    responses=content.get('productionNoteResponses',[])
    if not isinstance(responses,list):
        error(None,'responses_type','productionNoteResponses 须为数组');responses=[]
    seen=set()
    for item in noteitems.distinct(responses):
        if not isinstance(item,dict):error(None,'response_type','制作提醒回应须为对象');continue
        key=item.get('id');owner=item.get('owner');status=item.get('status')
        if owner=='acting' and stage!='acting':owner='plan'
        if key not in notes or not current_source(item):
            error(key,'source','制作提醒回应须引用当前06采用报告中的编号');continue
        seen.add(key)
        if owner not in STAGES:error(key,'owner','制作提醒 '+key+' 负责阶段无效');continue
        if status=='applied':
            valid=True
            if owner!=stage:
                error(key,'owner','制作提醒 '+key+' 状态为 applied 时 owner 须为本阶段 '+stage);valid=False
            try:locations(item,stage,content)
            except ValueError as exc:error(key,'location','制作提醒 '+key+' 的 '+str(exc));valid=False
            if valid:
                done[key].add(owner)
                if not responsibilities[key]-done[key] and key not in pending:
                    applied.add(key)
        elif status == 'pending' and stage == owner == 'asset_design':
            try:
                keys = normalize_where_ids(item)
                if not set(keys) <= identifiers(stage, content):
                    raise ValueError('待验位置须为本版实际素材卡')
                if not isinstance(item.get('reason'), str) or not item['reason'].strip():
                    raise ValueError('请写明出图后要核验的具体关系')
                for check in basis.get('imageChecks', []):
                    if check['id'] != key or not check['resolved']:
                        continue
                    evidence = check['material']
                    cards = {card['id']: card for card in content['assets']}
                    if (evidence['requirement'] == item['reason']
                            and [row['card'] for row in evidence['cards']] == [cards[k] for k in keys]):
                        applied.add(key)
            except ValueError as exc:
                error(key, 'location', '制作提醒 '+key+' '+str(exc))
        elif status == 'pending' and stage == owner == 'plan':
            if not isinstance(item.get('reason'), str) or not item['reason'].strip():
                error(key,'assignment','待核验须记录本段缺少的依据')
            try:
                locations(item, stage, content)
            except ValueError as exc:
                error(key,'location',str(exc))
        elif status==('assigned' if stage=='asset_design' else 'reassign'):
            if STAGES.index(owner)<=STAGES.index(stage) or not isinstance(item.get('reason'),str) or not item['reason'].strip():
                error(key,'assignment','制作提醒 '+key+' 转交须指定更后阶段及非空理由')
            else:
                owners[key]=owner
                responsibilities[key].add(owner)
                applied.discard(key)
        else:error(key,'status','制作提醒 '+key+' 回应状态无效')
    for key in sorted(required-seen):error(key,'missing_response','制作提醒 '+key+' 尚未回应（负责阶段：'+stage+'）')
    # A pending sibling can never be discharged by a different row.
    unresolved = {item['id'] for item in responses if isinstance(item,dict)
                  and item.get('id') in notes and item.get('status')=='pending'
                  and not any(c.get('row') == item and c.get('resolved') for c in basis.get('imageChecks',[]))}
    applied.difference_update(unresolved | pending)
    applied.difference_update(key for key in notes if responsibilities[key]-done[key])
    missing=set(notes)-applied
    if coverage:
        for key in sorted(missing):error(key,'unapplied','制作提醒 '+key+' 尚未落实（负责阶段：'+str(owners[key])+'）')
    return dict(owners=owners,applied=sorted(applied),missing=sorted(missing),problems=problems)


def check(stage,content,basis,coverage=False):
    if stage not in STAGES:return []
    return [p['message'] for p in coverage_status(stage,content,basis,coverage)['problems']]


def asset_ruling_material(material, content, basis):
    """Give the 07 expert the current checklist without reopening validated handoffs."""
    status = coverage_status('asset_design', content, basis)
    invalid = {problem['id'] for problem in status['problems']}
    # A mixed handoff still needs its original material for the 07 decision.
    groups = {}
    for row in noteitems.distinct(content.get('productionNoteResponses') or []):
        if isinstance(row,dict):
            groups.setdefault(row.get('id'),[]).append(row)
    forwarded = {key: owner for key, owner in status['owners'].items()
                 if owner != 'asset_design' and key not in invalid and len(groups.get(key,[])) == 1}
    if not forwarded:
        return material

    note_lists = {'productionNotes', 'productionNoteResponses', 'notes', 'responses', 'assignments'}

    def project(value):
        if isinstance(value, list):
            return [project(row) for row in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            if key in note_lists and isinstance(item, list):
                item = [row for row in item if not isinstance(row, dict) or row.get('id') not in forwarded]
            result[key] = project(item)
        return result

    result = project(material)
    if 'revisionHistory' in result:
        # Prior free-text orders can mix legitimate asset changes with obsolete
        # reminder requests. The current before/after and scope carry the edits.
        result['revisionHistory'].pop('recentReasons', None)
    result['productionNoteHandoffs'] = {
        owner: sum(target == owner for target in forwarded.values())
        for owner in STAGES if owner in forwarded.values()
    }
    return result


def model_context(db, eid):
    """Model projection; the full context remains available to coverage checks."""
    basis = context(db, eid)
    assignments = []
    for stage, content in basis['stages'].items():
        assignments.extend(dict(stage=stage, **{k: v for k, v in item.items()
                           if k in ('id', 'reportVersionId', 'owner', 'status', 'where', 'whereIds', 'reason', 'sceneIds')})
                           for item in content.get('productionNoteResponses', []) if isinstance(item, dict)
                           and isinstance(item.get('id'),str) and item.get('reportVersionId') in
                           basis['equivalentNoteReports'].get(item['id'],[]))
    for item in assignments:
        if item.get('status')=='applied':
            try:item['whereIds']=normalize_where_ids(item)
            except ValueError:pass  # Keep malformed historical evidence for targeted repair.
    return dict(reportVersionId=basis['reportVersionId'], notes=basis['notes'], assignments=assignments)


def scoped_handoff(data, scenes, stage='plan'):
    """Select the active work for one stage, then intersect its explicit scene scope."""
    def applies(row):
        return not scenes or not row.get('sceneIds') or not scenes.isdisjoint(row['sceneIds'])
    def local(row):
        if scenes and row.get('sceneIds'):
            return dict(row,sceneIds=[sid for sid in row['sceneIds'] if sid in scenes])
        return row
    owners = {'plan','acting'} if stage=='plan' else {stage}
    assignments = data.get('assignments') or []
    assigned = {r.get('id') for r in assignments if r.get('stage')=='asset_design'
                and r.get('status') in ('pending','applied','assigned')}
    chosen = [local(r) for r in assignments if r.get('owner') in owners and applies(r)
              and r.get('status') in ('assigned','reassign')]
    relevant = {r.get('id') for r in chosen}
    notes = [local(n) for n in data.get('notes',[]) if applies(n)
             and (n.get('id') not in assigned or n.get('id') in relevant)]
    ids = {n['id'] for n in notes}
    return dict(data, notes=notes, assignments=[r for r in chosen if r.get('id') in ids])


def scene_entries(entries, scenes):
    """Use the same frozen scene requirements for writing, review and acceptance."""
    source = next((json.loads(e['text']) for e in entries if e.get('role')=='production_note_assignments'),None)
    scoped = scoped_handoff(source,scenes) if source else None
    for e in entries:
        role = e.get('role')
        if role=='production_note_assignments' and scoped is not None:
            if scoped['notes']:
                yield dict(e,text=json.dumps(scoped,ensure_ascii=False))
        elif role in ('production_notes','director_decisions','production_supplements'):
            rows = json.loads(e['text'])
            if role=='production_notes':
                rows = (scoped or scoped_handoff(dict(notes=rows),scenes))['notes']
            elif isinstance(rows,list):
                rows = [r for r in rows if isinstance(r,dict) and (r.get('scope')=='episode'
                        or not (r.get('scenes') or r.get('sceneIds')) or not scenes
                        or scenes.intersection(r.get('scenes') or r.get('sceneIds')))]
            if rows:
                yield dict(e,text=json.dumps(rows,ensure_ascii=False))
        elif role=='adopted_stress':
            # The report itself has no extra 08 writing or review authority.
            if source is None and not any(a.get('role')=='production_notes' for a in entries):
                raw=e['text'].partition('\n\n')[2] if e['text'].startswith('工作台采用版本：') else e['text']
                try:
                    rows=json.loads(raw).get('productionNotes',[])
                except (ValueError,AttributeError):
                    continue
                notes=scoped_handoff(dict(notes=rows),scenes)['notes']
                if notes:yield dict(e,role='production_notes',text=json.dumps(notes,ensure_ascii=False))
        else:
            yield e
