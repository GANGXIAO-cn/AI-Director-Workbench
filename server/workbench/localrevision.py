"""Single-item revisions in 07/08. Keep the writer's scope and its source evidence together."""
import json

from . import decisions, productionnotes as pn, prompts, supplements, noteprotocol, noteitems
from .db import dumps
from .errors import Conflict, Rejected
from .storage import canonical, sha256_bytes
from .worksheet import asset_product_code
from .methodpack import method_entries, dedupe_method_entries
from .materialcontext import material_context

VERSION_NOTE = '按点名条目局部修订'
CARD_PROGRESS = '同一批素材卡返修进度，尚未合齐'
REGISTRATION_NOTE = '按专家裁决登记制作提醒'


def reminder_copy(version):
    return version['origin'] == 'combined' and version['note'] == REGISTRATION_NOTE


def card_batch(db, cid, eid, base, decision, edit):
    """Freeze the single expert order with each card, including a retried card."""
    if not cid or (edit or {}).get('field') != 'assets':
        return None
    row = db.execute('SELECT cursor FROM continuous_run WHERE id=? AND episode_id=?', (cid, eid)).fetchone()
    order = (json.loads(row[0]).get('nextRepair') if row else None) or {}
    cards = list(dict.fromkeys(order.get('assetIds') or []))
    if (len(cards) < 2 or order.get('stage') != 'asset_design'
            or order.get('repairDecision') != decision or order.get('baseVersionId') != base):
        return None
    done = list(dict.fromkeys(order.get('completedAssetIds') or []))
    pending = [key for key in cards if key not in done]
    if not pending or pending[0] != edit['id']:
        raise Conflict('本次素材返修的待处理卡已变化，请从当前进度接续')
    return dict(originalBaseVersionId=order.get('originalBaseVersionId') or base,
                assetIds=cards, completedAssetIds=done, pendingAssetIds=pending)


class RegistrationMismatch(Conflict):
    """A committed expectation and the stored candidate disagree inside the transaction."""


NOTES = "productionNoteResponses"
INSTRUCTION = (
    '只改单张已有素材卡时，在 revise 决定附 localEdit={"field":"assets","id":"素材编号"}。'
    '登记不齐、重复或缺少引文时保留合格正文，不派作者补表。正文缺必要动作或图错绑时，只点名对应正文或引用。'
    '旧登记错指实际动作时另附 obsoleteWhereIds 和原因。新增引用的商品或素材依赖可用 productCodes、dependsOn 点名。需要新增、删除或改多项时仍按实际范围返修。'
)


def index(items):
    return {item['id']: item for item in items if isinstance(item, dict) and isinstance(item.get('id'), str)}


def validate_scope(stage, scope, content, notes):
    if not isinstance(scope, dict) or stage not in ('asset_design', 'plan'):
        raise Rejected('局部修订需要 07 或 08 的具体范围')
    field, key = scope.get('field'), scope.get('id')
    if set(scope) - {'id', 'field', 'whereIds', 'sceneIds', 'productCodes', 'dependsOn', 'obsoleteWhereIds', 'expectedResponse', 'confirmedEvidence'}:
        raise Rejected('局部修订范围含未知字段')
    for name in ('whereIds', 'sceneIds', 'productCodes', 'dependsOn', 'obsoleteWhereIds'):
        if name in scope and (
            not isinstance(scope[name], list) or any(not isinstance(v, str) for v in scope[name])
        ):
            raise Rejected(name + ' 须为编号数组')
    if not isinstance(key, str):
        raise Rejected('请指定本次条目编号')
    if field == 'assets' and stage == 'asset_design' and key in index(content.get('assets', [])):
        return
    if field == 'shots' and stage == 'plan' and key in index(notes):
        locations = set(scope.get('whereIds') or [])
        if locations and locations <= (index(content['shots']).keys() | index(content['segments']).keys()):
            return
        raise Rejected('镜头修改须定位在当前候选')
    if field == 'assets' and stage == 'plan':
        raise Rejected('08 分镜阶段不得用 localEdit 修改 07 素材卡；如需换绑/移除错图请改用 referenceOps，或在 segments 中点名本场镜头就地调整画面描写')
    if field != NOTES or key not in index(notes):
        if stage == 'plan':
            raise Rejected('08 分镜局部修订仅支持本稿制作提醒（productionNoteResponses）或点名镜头（shots），不得指向素材卡')
        raise Rejected('局部修订须指向底稿的素材卡或当前采用报告的制作提醒')
    if 'confirmedEvidence' in scope and (not isinstance(scope['confirmedEvidence'],list) or not scope.get('expectedResponse')):
        raise Rejected('登记引文须随确定的登记结果提供')
    if 'expectedResponse' in scope:
        response = scope['expectedResponse']
        if not isinstance(response, dict) or response.get('id') != key:
            raise Rejected('登记决定与提醒编号不一致')
    locations = scope.get('whereIds', [])
    if not isinstance(locations, list) or any(
        not isinstance(v, str) or v not in pn.identifiers(stage, content) for v in locations
    ):
        raise Rejected('提醒核对位置须属于本版素材或分镜')


def material(wb, db, task, scope, content):
    eid, stage = task['episode_id'], task['stage']
    report = db.execute(
        """SELECT v.id,v.content FROM artifact a JOIN version v ON v.id=a.adopted_version_id
                           WHERE a.episode_id=? AND a.stage='stress'""",
        (eid,),
    ).fetchone()
    notes = json.loads(report['content']).get('productionNotes', []) if report else []
    validate_scope(stage, scope, content, notes)
    if scope.get('expectedResponse'):
        errors = noteprotocol.response_errors(stage, scope['id'], scope['expectedResponse'], content, pn.context(db, eid))
        if errors:raise Rejected('；'.join(errors))
    key, field = scope['id'], scope['field']
    rows = [r for r in content.get(NOTES, []) if isinstance(r, dict)]
    assets = index(content.get('assets', []))
    matching = noteitems.distinct([r for r in rows if r.get('id') == key])
    locations = set(scope.get('whereIds', []))
    locations.update(scope.get('expectedResponse', {}).get('whereIds', []))
    if field == 'shots':
        note = index(notes)[key]
        scenes = set(note.get('sceneIds', []))
        related = [note]
    elif field == NOTES:
        for old in matching:
            locations.update(noteitems.locations(old))
        note = index(notes)[key]
        scenes = set(note.get('sceneIds', []))
        related = [note]
    else:
        locations = {key}
        scenes = set(assets[key].get('sceneIds', []))
        ids = {r['id'] for r in rows if key in (r.get('whereIds') or [r.get('where')])}
        related = [n for n in notes if n['id'] in ids or scenes.intersection(n.get('sceneIds', []))]
    shots = [s for s in content.get('shots', []) if s['id'] in locations or s['segment'] in locations]
    if field == 'shots':
        # A segment and its individual shots may both be named. The segment row is
        # writable, but its other shots are context only when individual shots exist.
        named_segments = {s['segment'] for s in shots if s['id'] in locations}
        shots = [s for s in shots if s['id'] in locations or s['segment'] not in named_segments]
    cards = {k: v for k, v in assets.items() if k in locations}
    if not shots and not cards and field == NOTES:
        cards = {k: v for k, v in assets.items() if scenes.intersection(v.get('sceneIds', []))}
        shots = [s for s in content.get('shots', []) if s.get('origin', {}).get('scene') in scenes]
    for dep in scope.get('dependsOn', []):
        if dep not in assets:
            raise Rejected('指定的素材依赖不存在：' + dep)
        cards[dep] = assets[dep]
    pending = list(cards.values())
    while pending:
        for dep in pending.pop().get('dependsOn', []):
            if dep in assets and dep not in cards:
                cards[dep] = assets[dep]
                pending.append(assets[dep])
    for card in cards.values():
        scenes.update(card.get('sceneIds', []))
    scenes.update(s.get('origin', {}).get('scene') for s in shots)
    scenes.update(scope.get('sceneIds', []))
    segments = {s['segment'] for s in shots}
    script = wb._adopted_content(db, eid, 'script') or {}
    roles = {r for s in shots for r in s.get('visibleRoles', [])}
    roles.update(card.get('roleId') for card in cards.values())
    roles.update(c.get('roleId') for c in assets.values() if scenes.intersection(c.get('sceneIds', [])))
    raw_breakdown = script.get('breakdown', [])
    breakdown = (
        [s for s in raw_breakdown if isinstance(s, dict) and s.get('sceneId') in scenes]
        if isinstance(raw_breakdown, list)
        else []
    )
    roles.update(r for s in breakdown for r in s.get('roles', []) if isinstance(r, str))
    script_segments = [s for s in script.get('shootingSegments', []) if s.get('sceneId') in scenes]
    roles.update(r for s in script_segments for r in s.get('roles', []) if isinstance(r, str))
    chars = (wb._adopted_content(db, eid, 'characters') or {}).get('characters', [])
    ref_cards = set(cards) if field == 'assets' else (set(cards) & locations)
    codes = ({asset_product_code(cards[k]) for k in ref_cards if k in cards} - {None}) | set(scope.get('productCodes', []))
    products = []
    if codes:
        _, catalog = wb._project_resources(db, task['project_id'], eid)
        products = [p for p in catalog['products'] if p['code'] in codes]
    refs = {}
    if shots:
        shot_ids = {s['id'] for s in shots}
        for vid, ref in wb._plan_review_refs(db, eid, content).items():
            bound = sorted(shot_ids.intersection(ref['shots']))
            if bound:
                refs[vid] = dict(ref, shots=bound)
    for need in db.execute(
        'SELECT need_key,adopted_version_id FROM asset_need WHERE episode_id=? AND removed=0', (eid,)
    ):
        if need['need_key'] in ref_cards and need['adopted_version_id']:
            ref = refs.setdefault(need['adopted_version_id'], {})
            ref.setdefault('cards', []).append(need['need_key'])
    for p in db.execute('SELECT code,version_id FROM episode_product WHERE episode_id=?', (eid,)):
        if p['code'] in codes:
            refs.setdefault(p['version_id'], {})['product'] = p['code']
    assignments = []
    if stage == 'plan' and field == NOTES:
        basis = pn.context(db, eid)
        for upstream in ('asset_design', 'acting'):
            doc = basis['stages'][upstream]
            assignments.extend(r for r in doc.get(NOTES, []) if r.get('id') == key)
    kickoff = wb._kickoff(db, eid)
    applicable = decisions.applicable_decisions(db, eid, stage)
    decision_rows = [
        dict(code=r['code'], text=r['text'], scope=r['scope_kind'], scenes=r['scenes'])
        for r in applicable
        if r['scope_kind'] == 'episode' or scenes.intersection(r['scenes'])
    ]
    requirements = wb._stage_reference_entries(eid, stage)
    pack, profile = wb._episode_method(db, eid)
    group = wb._group_inputs(db, eid, stage, pack)
    custom = wb._custom_method_entries(db, task)
    methods = []
    if field == 'assets':
        methods = method_entries(pack, stage, profile)
        if products:
            from . import unifiedmethods

            methods += method_entries(unifiedmethods.load(), 'product_placement')
        disabled = wb.get_setting(f'method-options:{eid}:{stage}', [])
        methods = [m for m in methods if m['role'] != 'method' or m['name'] not in disabled]
    data = dict(
        stageRequirements=[
            dict(name=e['name'], text=e['text'])
            for e in dedupe_method_entries(requirements + methods + group + custom)
        ],
        cards=list(cards.values()),
        shots=shots,
        segments=[s for s in content.get('segments', []) if s['id'] in segments],
        notes=related,
        responses=matching if field == NOTES else [r for r in rows if r.get('id') in index(related)],
        assignments=assignments,
        scriptScenes=[s for s in script.get('scenes', []) if s['id'] in scenes],
        shootingSegments=script_segments,
        breakdown=breakdown,
        characters=[r for r in chars if r.get('id') in roles or r.get('name') in roles],
        standards=[
            r for k, r in wb._fixed_standards(db, eid).items() if k in {str(v).casefold() for v in roles}
        ],
        roleStates=[r for r in wb._role_states(db, eid) if r.get('role') in roles],
        products=products,
        references=refs,
        imageIds=sorted(refs),
        observations=material_context(
            db, eid, [dict(ref, assetVersionId=vid) for vid, ref in sorted(refs.items())]
        ),
        decisions=decision_rows,
        decisionNotes=[
            r
            for r in content.get('decisionNotes', [])
            if r.get('decision') in {d['code'] for d in decision_rows}
        ],
        supplements=[json.loads(e['text']) for e in supplements.entries(db, eid, scenes)],
        settings=kickoff['settings_snapshot'],
        kickoff=prompts.render_kickoff(kickoff, wb._source_text(db, kickoff)),
    )
    original_codes = {p['code'] for p in products} - {r.get('product') for r in refs.values()}
    if original_codes:
        data['catalogImageCodes'] = sorted(original_codes)
    return pn.model_value(data), report['id'] if report else None


def catalog_images(wb, db, task, codes):
    from io import BytesIO
    from PIL import Image
    from .images import image_attachment
    from .projectlibrary import original

    if codes:
        root, catalog = wb._project_resources(db, task['project_id'], task['episode_id'])
        for product in catalog['products']:
            if product['code'] in codes:
                with Image.open(BytesIO(original(root, product['path'], product['sha256']))) as im:
                    out = BytesIO()
                    im.save(out, format='PNG')
                    yield dict(image_attachment(product['code'], out.getvalue()), role='catalog_image')


def digest(data):
    return sha256_bytes(canonical(data))


def shot_patch_targets(scope, data):
    # Material already resolves segment-only requests to the shots it authorizes.
    # Every explicit shot is present there, so the remaining named IDs are segments.
    shot_ids = set(index(data['shots']))
    return dict(shots=sorted(shot_ids), segments=sorted(set(scope['whereIds']) - shot_ids))


def shot_writer_material(scope, data):
    targets = shot_patch_targets(scope, data)
    writable_segments = set(targets['segments'])
    packet = dict(data)
    segments = packet['segments']
    packet['segments'] = [row for row in segments if row['id'] in writable_segments]
    packet['editScope'] = targets
    packet['readOnly'] = dict(
        segments=[row for row in segments if row['id'] not in writable_segments],
        scriptScenes=packet.pop('scriptScenes'),
        shootingSegments=packet.pop('shootingSegments'),
    )
    return packet


def recover_reply(wb, db, run):
    """A worker can stop after the adapter saved a reply but before the ingest checkpoint."""
    from . import formatrepair
    from .replyformat import bind_writing_reply, document_to_internal
    from .stages import WRITABLE
    from .storage import write_atomic

    directory = wb.store.run_dir(run['id'])
    checkpoint = directory / 'local-reply.json'
    if checkpoint.is_file():
        return True
    from .continuous_recovery import INTERRUPTED

    if run['reason'] not in (*INTERRUPTED, '运行未完成'):
        return False
    task = db.execute('SELECT * FROM task WHERE id=?', (run['task_id'],)).fetchone()
    from .corrections import numbers
    for attempt in numbers(run):
        path = directory / f'raw-response-{attempt}.txt'
        if not path.is_file():
            continue
        try:
            raw_text = path.read_text(encoding='utf-8')
            reply = formatrepair.extract_complete_json(raw_text)
            if not isinstance(reply, dict):
                return False
            document = 'changes' not in reply
            result = (
                document_to_internal(run, task, reply, None, WRITABLE[task['stage']])
                if document
                else bind_writing_reply(run, task, reply)
            )
            if wb._precheck(run, task, 'draft', result):
                return False
        except (ValueError, TypeError):
            return False
        write_atomic(
            checkpoint,
            canonical(
                dict(
                    input=run['input_hash'],
                    raw=wb.store.put_blob(canonical(reply)),
                    document=document,
                    attempts=attempt - 1,
                    executor={},
                )
            ),
        )
        return True
    return False


def prose(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for child in value:
            yield from prose(child)
    elif isinstance(value, dict):
        for name in (
            'action',
            'description',
            'imagePrompt',
            'purpose',
            'startState',
            'endState',
            'attention',
            'continuity',
            'txtAnchor',
            'camera',
            'sound',
            'cut',
            'gridPrompt',
            'visual',
            'text',
            'direction',
            'dialogueCues',
            'cells',
            'limitations',
        ):
            yield from prose(value.get(name))
        for state in (value.get('propStates') or {}).values():
            yield from prose(state)


def scoped_shot_patch(updates, scope, data):
    targets = shot_patch_targets(scope, data)
    selected = {}
    for name, ids in targets.items():
        if not ids or name not in updates:
            continue
        rows = updates[name]
        if not isinstance(rows, list):
            raise ValueError(f'{name} 必须是修改行数组')
        if any(not isinstance(r, dict) or not isinstance(r.get('id'), str) or not r['id'] for r in rows):
            raise ValueError(f'{name} 修改行须有原 id')
        kept = [r for r in rows if r['id'] in ids]
        if len(index(kept)) != len(kept):
            raise ValueError(f'{name} 点名位置的编号重复')
        if kept:
            selected[name] = kept
    return selected


def merge(content, updates, scope, data, report, stage):
    field, key = scope['field'], scope['id']
    if field == 'shots':
        merged = dict(content)
        for name, rows in scoped_shot_patch(updates, scope, data).items():
            patches = index(rows)
            merged[name] = [dict(row, **patches.get(row['id'], {})) for row in content[name]]
            for before, after in zip(content[name], merged[name]):
                if any(before.get(k) != after.get(k) for k in ('id','segment','order')):
                    raise ValueError('局部动作修订不得移动其他镜头或段号')
        if merged == content:
            raise ValueError('未收到点名位置的实际修改')
        return merged
    rows = updates.get(field)
    selected = [r for r in rows if isinstance(r, dict) and r.get('id') == key] if isinstance(rows, list) else []
    if len(selected) != 1:
        raise ValueError('须提交点名条目的完整一行：' + key)
    patch = dict(selected[0])
    if field == 'assets':
        original = index(content.get('assets', [])).get(key)
        if original is None:
            raise ValueError('找不到点名素材卡：' + key)
        # Omitted fields carry the original's lettering, scene scope and source bindings.
        patch = dict(original, **patch)
        if patch == original:
            raise ValueError('未收到点名素材卡的实际修改：' + key)
    if field == NOTES:
        expected = scope.get('expectedResponse')
        if expected and any(patch.get(k) != v for k, v in expected.items()):
            raise noteprotocol.NoteConflict(key, ['登记结果未遵照专家确定的状态、负责人、落点或理由；如事实矛盾须交专家重新决定'])
        patch['reportVersionId'] = report
        if patch.get('status') == 'applied':
            locations = pn.normalize_where_ids(patch)
            sources = index(data['cards'] + data['shots'])
            seg_shot_ids = {}
            for seg in data['segments']:
                seg_shots = [s for s in data['shots'] if s['segment'] == seg['id']]
                sources[seg['id']] = [seg, *seg_shots]
                seg_shot_ids[seg['id']] = {s['id'] for s in seg_shots}
            evidence = patch.get('evidence')
            if not isinstance(evidence, list) or any(not isinstance(e, dict) for e in evidence):
                raise ValueError('已落实的每个位置须提供本稿准确引文')
            for loc in locations:
                acceptable_ids = {loc} | seg_shot_ids.get(loc, set())
                if loc not in sources or not any(
                    e.get('whereId') in acceptable_ids
                    and any(pn.contains_quote(t, e.get('quote')) for t in prose(sources[loc]))
                    for e in evidence
                ):
                    raise ValueError('缺少对应正文引文：' + loc)
            prior = noteitems.target(content.get(field, []), patch, scope, stage) or {}
            retained = set(prior.get('whereIds') or ([prior['where']] if prior.get('where') else []))
            dropped = retained.intersection(sources) - set(locations)
            if dropped - set(scope.get('obsoleteWhereIds', [])):
                raise ValueError('须保留本轮未点名更正的其他落实位置')
    items = content.get(field, [])
    if field == NOTES:
        return dict(content, **{field:noteitems.update(items,patch,scope,stage)})
    result = [patch if r.get('id') == key else r for r in items]
    if key not in index(items):
        result.append(patch)
    return dict(content, **{field: result})


def _registration_evidence(doc, response, scope, report):
    """Resolve each citation inside its named object in the frozen manuscript."""
    prior = noteitems.target(doc.get(NOTES, []), dict(response,reportVersionId=report), scope, response.get('owner')) or {}
    same_report = prior.get('reportVersionId') == report
    saved = prior.get('evidence', []) if same_report else []
    cards = index(doc.get('assets', []))
    shots = index(doc.get('shots', []))
    segments = index(doc.get('segments', []))
    evidence = []
    for loc in pn.normalize_where_ids(response):
        rows = [row for mapping in (cards, shots, segments) if (row := mapping.get(loc))]
        if loc in segments:
            rows.extend(shot for shot in shots.values() if shot.get('segment') == loc)
        sources = {row['id']: list(prose(row)) for row in rows}
        def citations(items):
            return [item for item in items if isinstance(item, dict)
                    and item.get('whereId') in sources and isinstance(item.get('quote'), str)
                    and item['quote'].strip()]
        quotes = citations(scope.get('confirmedEvidence', [])) or citations(saved)
        if not quotes and same_report and prior.get('status') == 'applied' and loc in pn.normalize_where_ids(prior):
            # Older records name the card/shot but omit its quoted description/action.
            fields = [row.get('description') if row['id'] in cards else row.get('action') for row in rows]
            lines = [(row['id'], line.strip()) for row, field in zip(rows, fields)
                     if isinstance(field, str) for line in field.splitlines() if line.strip()]
            if len(lines) == 1:
                quotes = [dict(whereId=lines[0][0], quote=lines[0][1])]
        if not quotes:
            return []
        for item in quotes:
            quote = item['quote']
            if sum(text.count(quote) for text in sources[item['whereId']]) != 1:
                return []
            if item not in evidence:
                evidence.append(item)
    return evidence


def registration_basis(db, eid, stage):
    """Bind an order to the decisions and the actual requirements seen at judgment."""
    report = db.execute("""SELECT v.content FROM artifact a JOIN version v ON v.id=a.adopted_version_id
                            WHERE a.episode_id=? AND a.stage='stress'""",(eid,)).fetchone()
    notes = json.loads(report[0]).get('productionNotes',[]) if report else []
    return digest([pn.handoff_value(notes),decisions.decision_entries(db,eid,stage)])


def register_confirmed(wb, cid, art, base, scopes, *, per_scene=False, expected_basis=None):
    """Apply the expert's exact registration in one receipt before creating a writer task."""
    from .db import transaction
    with transaction(wb.db_path) as db:
        doc = json.loads(wb._version_of(db, base, art['id'])['content'])
        basis = pn.context(db, art['episode_id'])
        if expected_basis and expected_basis!=registration_basis(db,art['episode_id'],art['stage']):
            raise Conflict('导演决定或制作要求已更新，原登记未写入，须按当前依据核对')
        def apply():
            live = db.execute("SELECT adopted_version_id FROM artifact WHERE id=?", (art['id'],)).fetchone()
            run = db.execute("SELECT cursor,pause_requested,state FROM continuous_run WHERE id=? AND episode_id=?",
                             (cid,art['episode_id'])).fetchone()
            if (live[0]!=art.get('adopted_version_id') or run and
                    (run['state']!='running' or run['pause_requested'] or json.loads(run['cursor']).get('pendingUserChange'))):
                raise Conflict('待登记时导演已更新依据或暂停，保留原裁决，按当前稿核对')
            # The display projection may renumber old receipts or add virtual
            # judgments. Only persist the named edits and proven lost handoffs.
            merged = (noteitems.recover_design(db,art['episode_id'],base,doc,links=basis['noteLinks'])
                      if art['stage']=='asset_design' else doc)
            if per_scene:
                from . import boardnotes
                prior = boardnotes.with_saved_parts(db, base, doc.get(NOTES, []))
                merged = boardnotes.apply_edits(prior, doc, scopes, basis)
            for scope in ([] if per_scene else scopes):
                data, report = material(wb, db, art, scope, merged)
                response = dict(scope['expectedResponse'])
                if response['status'] == 'applied':
                    response['evidence'] = _registration_evidence(doc, response, scope, report)
                    if not response['evidence']:
                        response.update(status='pending', reason='本稿缺少可唯一定位的落实引文')
                        scope = dict(scope, expectedResponse={k:v for k,v in response.items() if k!='evidence'})
                        response.pop('evidence')
                merged = merge(merged, {NOTES:[response]}, scope, data, report, art['stage'])
            if merged == doc:
                return base
            # The persistence path can normalize its input in place. Keep a
            # separate, immutable expectation for the whole-document comparison.
            saved = wb._new_version(db, art['id'], base, 'combined', json.loads(dumps(merged)),
                                   note=REGISTRATION_NOTE, same_edition=True, continuous_id=cid)
            readback = json.loads(wb._version_of(db, saved, art['id'])['content'])
            if readback != merged or {k:v for k,v in readback.items() if k != NOTES} != {k:v for k,v in doc.items() if k != NOTES}:
                fields = sorted(k for k in set(merged) | set(readback) if merged.get(k)!=readback.get(k))
                expected = [r for r in merged.get(NOTES,[]) if r not in readback.get(NOTES,[])]
                unexpected = [r for r in readback.get(NOTES,[]) if r not in merged.get(NOTES,[])]
                raise RegistrationMismatch('制作提醒局部登记未按预期保存，保留原裁决与底稿。差异字段：'+'、'.join(fields)
                               +'；未保存：'+dumps(expected)+'；多出：'+dumps(unexpected))
            return saved
        payload = [base, basis['reportVersionId'], scopes]
        if expected_basis:payload.append(expected_basis)
        if per_scene:
            payload.append('sceneNoteEdits')
        key=cid+':registration:'+digest(payload)
        prior=wb._existing_command(db,key,'registration',payload)
        if prior is not None:
            return prior
        saved=apply()
        if saved==base:
            return base
        return wb._command(db,key,'registration',payload,lambda:saved)


def local_manifest(wb, db, vid):
    r = db.execute(
        'SELECT r.manifest_relpath FROM version v JOIN run r ON r.id=v.source_run_id WHERE v.id=? AND v.note IN (?,?)',
        (vid, VERSION_NOTE, CARD_PROGRESS),
    ).fetchone()
    return wb.store.load_manifest(r[0])[0] if r else {}


def pending_edits(wb, db, vid, adopted):
    """A narrowed expert packet must cover the entire change since the last adoption."""
    edits = []
    while vid and vid != adopted:
        manifest = local_manifest(wb, db, vid)
        if not edits and manifest.get('assetBatch'):
            # The initial checklist can itself be an unadopted draft. Include all
            # siblings of this order without reopening its other cards.
            adopted = manifest['assetBatch']['originalBaseVersionId']
        if not manifest.get('localEdit'):
            return []
        parent = db.execute('SELECT base_id FROM version WHERE id=?', (vid,)).fetchone()[0]
        edits.append((parent, manifest['localEdit']))
        vid = parent
    return edits


def head_for_reply(wb, db, task, manifest):
    """Only compose concurrent local edits on a verifiable line of candidates."""
    base = manifest['baseVersionId']
    art = db.execute('SELECT * FROM artifact WHERE id=?', (task['artifact_id'],)).fetchone()
    adopted = art['adopted_version_id']
    latest = wb._latest_version(db, task['artifact_id'])
    if adopted and adopted != manifest['localAdopted'] and adopted not in wb._ancestors(db, latest):
        raise Conflict('采用稿已变化，请按当前依据处理')
    head = latest
    if latest == manifest['localHead'] and latest != base:
        # A specifically selected base can coexist with an unrelated draft.
        # A newer compatible local candidate, however, already contains edits.
        if base not in wb._ancestors(db, latest) or not local_manifest(wb, db, latest).get('localEdit'):
            head = base
        else:
            try:
                check_adoption(wb, db, art, latest, adopted)
            except Conflict:
                head = base
    current = head
    while current != base:
        v = wb._version_of(db, current, task['artifact_id'])
        if not local_manifest(wb, db, current).get('localEdit') or not v['base_id']:
            raise Conflict('候选底稿已变化，请按现稿继续局部修订')
        current = v['base_id']
    if adopted and adopted not in wb._ancestors(db, head):
        raise Conflict('采用稿已变化，请按当前依据处理')
    return head


def verify_material(wb, db, task, manifest, content):
    try:
        data, report = material(wb, db, task, manifest['localEdit'], content)
    except Rejected as exc:
        raise Conflict('局部修订依据已变化：' + str(exc)) from exc
    if digest(data) != manifest['localBasis']:
        raise Conflict('本条素材、提醒或引用依据已变化，须按当前稿重新核对')
    return data, report


def check_adoption(wb, db, art, vid, previous):
    """Check every still-unadopted edit in a composed candidate, in the adoption transaction."""
    current = vid
    while current and current != previous:
        manifest = local_manifest(wb, db, current)
        if not manifest.get('localEdit'):
            break
        if previous != manifest['localAdopted'] and previous not in wb._ancestors(db, current):
            raise Conflict('局部候选未包含当前采用稿，须先核对改动')
        parent = wb._version_of(db, current, art['id'])['base_id']
        base = wb._version_of(db, parent, art['id'])
        verify_material(wb, db, art, manifest, json.loads(base['content']))
        current = parent


def impacts(wb, db, eid, stage, old, new):
    """None means the normal whole-stage propagation still applies."""
    if not old or stage not in ('asset_design', 'plan'):
        return None
    fields = {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}
    if stage == 'asset_design' and 'assets' in fields:
        fields.discard('decisionNotes')
    if fields - ({NOTES, 'assets'} if stage == 'asset_design' else {NOTES}):
        return None
    if not fields:
        return []
    before = index(old.get('assets', []))
    after = index(new.get('assets', []))
    if list(before) != list(after):
        return None  # Additions, removals and resequencing belong to the ordinary flow.
    changed = {k for k in after if before[k] != after[k]}
    targets = {}

    def add(target, reason):
        targets.setdefault(target, []).append(reason)

    # A reminder can have multiple simultaneous owners and multiple locations.
    # Compare effective work, independent of row order and duplicate receipts.
    def grouped(doc):
        result={}
        for row in doc.get(NOTES, []):
            if not isinstance(row,dict) or not isinstance(row.get("id"),str):
                continue
            work=result.setdefault(row["id"],{})
            slot=(row.get("owner"),row.get("status"))
            work.setdefault(slot,set()).update(noteitems.locations(row))
        return result

    original, revised = map(grouped,(old,new))
    for key in sorted(original.keys() | revised.keys()):
        was, now = original.get(key, {}), revised.get(key, {})
        if stage=='plan' and ('plan','applied') in was and ('plan','applied') in now:
            prior, current = was['plan','applied'], now['plan','applied']
            if prior != current and wb._adopted_content(db, eid, 'prompts'):
                segments = {s['id']: s['segment'] for s in new.get('shots', [])}
                def located(places):
                    return {segments.get(i, i) for i in places}
                for sid in sorted(located(prior) ^ located(current)):
                    add('prompts:segment:' + sid, '制作提醒 ' + key + ' 的分镜落实段已变化')
        for owner in {role for role,_ in now.keys()-was.keys()} & ({'plan','prompts'} - {stage}):
            if wb._adopted_content(db, eid, owner):
                add(f'{owner}:note:{key}', '制作提醒 ' + key + ' 的分工变化')
    if changed:
        affected = set(changed)
        while True:
            extra = {k for k, v in after.items() if affected.intersection(v.get('dependsOn', []))} - affected
            if not extra:
                break
            affected.update(extra)
        existing_images = {
            r['need_key']
            for r in db.execute(
                'SELECT need_key FROM asset_need WHERE episode_id=? AND removed=0 AND adopted_version_id IS NOT NULL',
                (eid,),
            )
        }
        for key in sorted(affected & existing_images):
            add('asset_design:asset:' + key, '核对此卡的采用图与修改后的设计或依赖：' + key)
        images = {
            r['adopted_version_id']
            for r in db.execute(
                'SELECT adopted_version_id,need_key FROM asset_need WHERE episode_id=? AND removed=0', (eid,)
            )
            if r['need_key'] in affected and r['adopted_version_id']
        }
        plan = wb._adopted_content(db, eid, 'plan') or {}
        bound = (
            {
                s
                for vid, ref in wb._plan_review_refs(db, eid, plan).items()
                if vid in images
                for s in ref['shots']
            }
            if plan
            else set()
        )
        for shot in plan.get('shots', []):
            if shot['id'] in bound or affected.intersection(shot.get('propStates') or {}):
                add('plan:segment:' + shot['segment'], shot['id'] + ' 引用本次变更的素材')
        prompt = wb._adopted_content(db, eid, 'prompts') or {}
        for sid, seg in prompt.get('segments', {}).items():
            if any(r.get('assetVersionId') in images for r in seg.get('refs', [])):
                add('prompts:segment:' + sid, '本段采用的参考图所依赖的素材已变更')
    return [dict(target=k, reason='；'.join(reasons)) for k, reasons in sorted(targets.items())]


def route_note(wb, cid, stage, vid, key, reason, inspected=(), inspected_sources=(), *, references_checked=False):
    """The expert distinguishes a bad register entry from actual missing creative work."""
    from .db import connect

    eid = wb._continuous_record(cid)['episode_id']
    doc = wb._continuous_version(vid)
    scope = dict(field=NOTES, id=key, whereIds=list(inspected))
    with connect(wb.db_path) as db:
        task = dict(stage=stage, episode_id=eid, project_id=wb._episode_in(db, eid)['project_id'])
        data, _ = material(wb, db, task, scope, doc)
        upstream = {
            s: wb._adopted_content(db, eid, s)
            for s in ('story', 'characters', 'world', 'treatment', 'script', 'asset_design')
            if s != stage
        }
        # An index is sufficient for pointing to a different item. Its actual
        # content will be frozen and supplied before any writing or adoption.
        allowed = pn.identifiers(stage, doc)
        data['locations'] = {
            r['id']: r.get('title') or r.get('purpose') or r.get('segment', '')
            for field in ('assets', 'segments', 'shots')
            for r in doc.get(field, [])
        }
        data['upstreamStages'] = [s for s in upstream if upstream[s]]
        basis_notes = pn.context(db, eid)
        frozen_basis = registration_basis(db,eid,stage)
        catalog, sources = noteprotocol.evidence_catalog(wb, db, eid, stage)
        data['evidenceCatalog'] = catalog
        data['inspectedSources'] = {k: sources[k] for k in inspected_sources if k in sources}
        data['recordContract'] = pn.RECORD_CONTRACT
        failures = wb._continuous_record(cid)['cursor'].get('noteConflictHistory', {})
        data['previousFailures'] = [dict(attempt=digest(rid), **item) for rid, item in list(failures.items())[-3:] if item['id'] == key]
        for item in data['previousFailures']:item.pop('version', None)
        for packet in data['inspectedSources'].values():
            if packet['stage'] == 'asset_design' and packet.get('field') == 'assets':
                card = packet['content']
                if isinstance(card, dict) and card.get('id'):
                    evidence, _ = material(wb, db, dict(task, stage='asset_design'), dict(field='assets', id=card['id']), upstream['asset_design'])
                    packet['references'] = evidence['references']
                    packet['observations'] = evidence['observations']
                    data['imageIds'] = sorted(set(data['imageIds']) | set(evidence['imageIds']))
        seen = {r['id'] for field in ('cards', 'shots', 'segments') for r in data[field]}

    def validate(answer):
        if (
            not isinstance(answer, dict)
            or not isinstance(answer.get('reason'), str)
            or not answer['reason'].strip()
        ):
            return ['给出本次判断与实际依据']
        obsolete = answer.get('obsoleteWhereIds', [])
        if not isinstance(obsolete, list) or any(not isinstance(i, str) or i not in allowed for i in obsolete):
            return ['obsoleteWhereIds 只用于明确指出已失效的旧落点']
        mode = answer.get('mode')
        if mode == 'upstream':  # Historical expert replies described the source, not the writing target.
            mode = 'body'
        ids = answer.get('whereIds')
        modes = ('record', 'body', 'reference', 'inspect') if stage == 'plan' else ('record', 'body', 'inspect')
        if (
            mode not in modes
            or not isinstance(ids, list)
            or any(not isinstance(i, str) or i not in allowed for i in ids)
        ):
            return ['选择当前稿的处理方式并列出有效落点']
        if mode == 'reference' and references_checked:
            return ['点名引用已经核对。如正文已落实请给出登记参数，否则点名正文改法']
        if mode in ('body','reference') and (not ids or not set(ids) <= data['locations'].keys()):
            return ['正文缺失须点名对应卡、镜头或段']
        requests = answer.get('sourceKeys', [])
        if not isinstance(requests, list) or any(not isinstance(k, str) or k not in sources for k in requests):
            return ['sourceKeys 只能选择 evidenceCatalog 中真实存在的资料键；目录没有的记录不能当作已存在']
        if mode == 'inspect' and not (set(ids) - seen or set(requests) - set(inspected_sources)):
            return ['这些位置和资料已提供或已确认缺失，请据现有依据作可执行决定，或点名尚未读取的资料']
        if mode == 'record':
            errors = noteprotocol.response_errors(stage, key, answer.get('response'), doc, basis_notes)
            if errors:return errors
            if not set(answer['response']['whereIds']).issubset(set(ids)):
                return ['whereIds 须包含登记 response 的全部落点以便提供准确正文']
        return []

    note_instruction = (
        '只判断这一条制作提醒。依据实际正文、图片用途和导演要求判断。reply 提交 {mode,whereIds,reason,stage}。'
        '正文已落实或仅须登记转交用 record，点名准确位置与依据。只有旧登记指错动作时另填 obsoleteWhereIds 并解释。正文有错用 body，点名位置、错误和改法。08 正文正确、仅错绑图片用 reference。'
        '08 的 body 只把确实要改的当前段或镜号列入 whereIds。只用于核对时序、承接或已经拍对的邻段，'
        '在 reason 中明写「仅作衔接参考，沿用原样」，把具体改法限定在 whereIds。'
        'record 可另附 evidence 数组，逐项给出 whereId 和该处正文逐字 quote 供系统直接回填。record 必须同时提交 response={id,owner,status,whereIds,reason}，按 recordContract 给出可执行的完整登记结果，不用待核验冒充落实。'
        '证据不足时用 inspect，以 whereIds 点名其他位置，或 sourceKeys 从 evidenceCatalog 选择上游资料。目录未列的报告不能假设存在；已确认缺项不能重复空查。'
        '资料不足不等于上游错误；按本阶段尺度判断是否需局部补充、修改或现有依据已足够，不额外要求精确实测。上游采用稿只作标准。把时序或衔接问题落实为当前阶段的具体改法和位置，禁止回退。禁止仅凭编号认定动作成立。'
    )
    basis_token = digest([sorted(inspected), sorted(inspected_sources)])
    if stage == 'plan':
        from . import boardsegments
        answer, basis, data = boardsegments.run_scene_note_ruling(
            wb,
            cid,
            vid,
            key,
            data,
            reason,
            doc,
            note_instruction,
            validate,
            basis_token,
            allowed=allowed,
            sources=sources,
            seen=seen,
            inspected_sources=inspected_sources,
            references_checked=references_checked,
            basis_notes=basis_notes,
        )
    else:
        answer, basis = wb._continuous_bounded_json(
            cid,
            '单条制作提醒核对',
            vid + ':' + key + ':' + basis_token,
            note_instruction,
            pn.model_value(dict(data, problem=reason)),
            validate,
            stage=stage,
        )
    ids = answer.get('whereIds', [])
    requested_sources = set(answer.get('sourceKeys', []))
    if set(ids) - seen or requested_sources - set(inspected_sources):
        return route_note(wb, cid, stage, vid, key, reason, sorted(seen | set(inspected) | set(ids)),
                          sorted(set(inspected_sources) | requested_sources), references_checked=references_checked)
    if answer.get('sceneNoteEdits') and answer['mode']=='record':
        return ordered_revision(wb,cid,eid,stage,vid,answer['reason'],[],None,f'note:{key}:{basis}',
                                scene_edits=answer['sceneNoteEdits'],expected_basis=frozen_basis)
    if answer['mode']=='upstream':
        evidence=dict(problem=answer['reason'],note=key,locations=ids,
                      current=data.get('segmentFindings') or [r for k in ('assets','segments','shots') for r in doc.get(k,[]) if r['id'] in ids])
        order,basis=wb._continuous_bounded_json(cid,'本阶段动作处理',vid+':'+key,
            '上游稿作为标准。根据所列动作、时间与空间关系，在当前成果内提出可执行的拍摄或素材处理。'
            '只提交 {stage, instruction}；instruction 写观众能看见的动作、顺序或切点。',
            evidence,lambda a: [] if isinstance(a,dict) and a.get('stage')==stage and isinstance(a.get('instruction'),str)
            and a['instruction'].strip() and a['instruction']!=answer['reason'] else ['须给出当前阶段的具体改法'],stage=stage)
        answer=dict(answer,mode='body',reason=order['instruction'])
    scope = dict(scope, whereIds=ids)
    if answer['mode'] == 'record':
        scope['expectedResponse'] = answer['response']
    if answer.get('obsoleteWhereIds'):
        scope['obsoleteWhereIds'] = answer['obsoleteWhereIds']
    if answer.get('mode') == 'record' and answer['response']['status'] == 'applied':
        evidence = [e for r in data.get('segmentFindings', []) for e in r.get('evidence', [])]
        if isinstance(answer.get('evidence'), list):
            evidence.extend(answer['evidence'])
        if evidence:
            scope['confirmedEvidence'] = evidence
    segments = sorted(
        {s['segment'] for s in doc.get('shots', []) if s['id'] in ids}
        | {s['id'] for s in doc.get('segments', []) if s['id'] in ids}
    )
    if answer['mode'] == 'body':
        scope = dict(field='assets', id=ids[0]) if stage == 'asset_design' and len(ids) == 1 else None
        if stage == 'plan':
            scope = dict(field='shots', id=key, whereIds=ids)
        if stage == 'asset_design' and len(ids) > 1:
            for key_id in dict.fromkeys(ids):
                vid = ordered_revision(wb, cid, eid, stage, vid, answer['reason'], [],
                                       dict(field='assets', id=key_id), f'note:{key}:{basis}:{key_id}')
            return vid
    if answer['mode'] == 'reference':
        from . import planscenes, referenceops, revisionreview

        operations = []
        reasons = []
        with connect(wb.db_path) as db:
            script_doc = wb._adopted_content(db, eid, 'script')
        resolved = planscenes.resolve_plan_scenes(doc, script_doc)
        seg_set = set(segments)
        scene_groups = [
            (u['sceneId'], [sid for sid in u['segmentIds'] if sid in seg_set])
            for u in resolved['scenes']
        ]
        scene_groups = [(sc, sids) for sc, sids in scene_groups if sids]
        for scene_id, scene_segs in scene_groups:
            scene_seg_set = set(scene_segs)
            shots = [
                s for s in doc['shots']
                if s['segment'] in scene_seg_set and (s['id'] in ids or s['segment'] in ids)
            ]
            if not shots:
                continue
            with connect(wb.db_path) as db:
                packet, candidates = referenceops.material(wb, db, eid, doc, [s['id'] for s in shots])
            packet.update(reviewScene=scene_id, problem=answer['reason'], shots=shots, reminder=index(data['notes'])[key])
            choice, _ = wb._continuous_bounded_json(
                cid, '提醒引用核对', vid + ':' + key + ':' + scene_id,
                f'按分场（{scene_id}）检查实际图片，只纠正本场点名镜头的引用，严禁跨分场对照。已有引用可用时可 adopt 并说明理由。' + referenceops.INSTRUCTION,
                packet, lambda a: referenceops.validate(a, packet) or (
                    [] if a.get('reason') and (a.get('action') == 'adopt' or a.get('referenceOps') and a.get('manuscriptChange') is False)
                    else ['给出局部换绑或沿用的依据']), stage=stage)
            if choice.get('referenceOps'):
                operations.extend(referenceops.resolve(choice, candidates, doc))
                reasons.append(choice['reason'])
        if operations:
            gate = wb.adoption_gate(vid)
            detail = dict(
                versionId=vid,
                decision='revise',
                segments=segments,
                review=gate.get('review'),
                acceptance=gate.get('revisionAcceptance'),
                referenceOps=operations,
                referenceBasis={s['id']: referenceops.shot_basis(s) for s in doc['shots']},
                manuscriptChange=False,
                referencePlanBase=wb._continuous_record(cid)['cursor']['base'].get(stage),
            )
            order = referenceops.record_order(wb, cid, vid, '；'.join(reasons), detail)
            referenceops.apply(wb, cid, vid, order)
            review = revisionreview.prepare(wb, cid, stage, vid)
            if review:
                wb._stage_ruling(cid, stage, dict(id=vid, content=doc), wb.adoption_gate(vid), review)
        return route_note(wb,cid,stage,vid,key,'本轮点名引用已核对，请依据当前绑定确认提醒是否落实。'+answer['reason'],ids,inspected_sources,references_checked=True)
    return ordered_revision(wb, cid, eid, stage, vid, answer['reason'], segments, scope, f'note:{key}:{basis}',
                            frozen_basis if answer['mode']=='record' else None)


def ordered_revision(wb, cid, eid, stage, vid, reason, segments, scope, token, expected_basis=None, *, scene_edits=None):
    gate = wb.adoption_gate(vid)
    detail = dict(
        versionId=vid,
        decision='revise',
        segments=segments,
        review=gate.get('review'),
        acceptance=gate.get('revisionAcceptance'),
        localEdit=scope,
    )
    if expected_basis:
        detail['registrationBasis']=expected_basis
    if scene_edits:
        detail['sceneNoteEdits']=scene_edits
    # A stable order also ties 08 acceptance to the correct first review.
    from .db import transaction, new_id

    with transaction(wb.db_path) as db:
        if expected_basis and expected_basis!=registration_basis(db,eid,stage):
            raise Conflict('导演决定或制作要求已更新，原登记未写入，须按当前依据核对')

        def record():
            oid = new_id()
            db.execute(
                'INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                (oid, cid, eid, stage, 'expert_judgment', vid, reason, dumps(detail), wb.clock()),
            )
            return oid

        payload = [vid,reason,segments,scope]
        if scene_edits:
            payload.extend([scene_edits,expected_basis])
        order = wb._command(db, f'{cid}:local-order:{vid}:{token}', 'local_order', payload, record)
    if scene_edits:
        return register_confirmed(wb,cid,wb._continuous_art(eid,stage),vid,scene_edits,
                                  per_scene=True,expected_basis=expected_basis)
    if scope and scope.get('field') == NOTES and scope.get('expectedResponse'):
        return register_confirmed(wb, cid, wb._continuous_art(eid, stage), vid, [scope], expected_basis=expected_basis)
    job = wb._continuous_create(
        cid,
        stage,
        reason,
        base=vid,
        repair_decision=order,
        local_edit=scope,
        plan_segments=(segments or None) if stage == 'plan' else None,
    )
    return wb._written_candidate(job)


def repair_invalid_note(wb, cid, stage, vid):
    from .db import connect

    if stage not in ('asset_design', 'plan'):
        return vid
    eid = wb._continuous_record(cid)['episode_id']
    doc = wb._continuous_version(vid)
    with connect(wb.db_path) as db:
        basis = pn.context(db, eid)
        problems = pn.coverage_status(stage, doc, basis)['problems']
    keys = {p['id'] for p in problems}
    if not keys or not keys.issubset(index(basis['notes'])):
        return vid
    key=next(n['id'] for n in basis['notes'] if n['id'] in keys)
    wb._continuous_problem(
        cid, '；'.join(p['message'] for p in problems if p['id']==key), stage=stage, repair_base=vid, note_key=key
    )


def recheck_impact(wb, cid, impact_id):
    """Resolve only the indicated card, note or segment through its owning stage."""
    from .db import connect

    run = wb._continuous_checkpoint(cid)
    eid = run['episode_id']
    with connect(wb.db_path) as db:
        impact = db.execute(
            "SELECT * FROM impact WHERE id=? AND episode_id=? AND kind='local_revision' AND state='pending'",
            (impact_id, eid),
        ).fetchone()
        if not impact:
            return True
        stage, kind, key = impact['target_ref'].split(':', 2)
        art = db.execute('SELECT * FROM artifact WHERE episode_id=? AND stage=?', (eid, stage)).fetchone()
        vid = art['adopted_version_id']
        doc = wb._adopted_content(db, eid, stage)
        source = impact['source_ref'].split(':', 1)[1]
        source_row = db.execute(
            'SELECT previous_version_id,content FROM adoption a JOIN version v ON v.id=a.version_id WHERE v.id=? ORDER BY a.rowid DESC LIMIT 1',
            (source,),
        ).fetchone()
        before = json.loads(
            db.execute(
                'SELECT content FROM version WHERE id=?', (source_row['previous_version_id'],)
            ).fetchone()[0]
        )
        after = json.loads(source_row['content'])
        old, new = index(before.get('assets', [])), index(after.get('assets', []))
        changes = [
            dict(before=old.get(k), after=new.get(k))
            for k in sorted(old.keys() | new.keys())
            if old.get(k) != new.get(k)
        ]
        old_notes, new_notes = index(before.get(NOTES, [])), index(after.get(NOTES, []))
        note_changes = [
            dict(before=old_notes.get(k), after=new_notes.get(k))
            for k in sorted(old_notes.keys() | new_notes.keys())
            if old_notes.get(k) != new_notes.get(k)
        ]
        current = doc or {}
        active = bool(vid)
        if kind == 'asset':
            active = active and key in index(current.get('assets', []))
        if kind == 'segment':
            ids = (
                set(current.get('segments', {}))
                if stage == 'prompts'
                else set(index(current.get('segments', [])))
            )
            active = active and key in ids
        if kind == 'note' and stage == 'prompts':
            # A legacy request for a registration row never licenses a 09 rewrite.
            active = False
        elif kind == 'note':
            basis = pn.context(db, eid)
            upstream = pn.coverage_status(stage, {}, basis)
            active = active and upstream['owners'].get(key) == stage and key not in upstream['applied']
        if not active:
            wb.resolve_impact(impact_id, f'{cid}:settle-local:{impact_id}')
            return True
        if kind == 'asset':
            packet, _ = material(wb, db, art, dict(field='assets', id=key), doc)
        elif kind == 'segment':
            plan = wb._adopted_content(db, eid, 'plan') or {}
            shots = [s for s in plan.get('shots', []) if s['segment'] == key]
            ids = {s['id'] for s in shots}
            refs = [
                dict(r, shots=sorted(ids.intersection(r['shots'])))
                for r in wb._plan_review_refs(db, eid, plan).values()
                if ids.intersection(r['shots'])
            ]
            packet = dict(shots=shots, references=refs, imageIds=[r['assetVersionId'] for r in refs])
            if stage == 'prompts':
                packet['prompt'] = doc['segments'].get(key)
                packet['imageIds'] = sorted(
                    set(packet['imageIds'])
                    | {r['assetVersionId'] for r in (packet['prompt'] or {}).get('refs', [])}
                )
    waiting = run['cursor'].get('localImpactCandidate') or {}
    if waiting.get('impact') == impact_id and vid in (waiting['base'], waiting['version']):
        if vid == waiting['base']:
            wb._continuous_adopt(cid, stage, waiting['version'])
        wb.resolve_impact(impact_id, f'{cid}:settle-local:{impact_id}')
        return True

    def accept(revised):
        wb._continuous_cursor(cid, localImpactCandidate=dict(impact=impact_id, base=vid, version=revised))
        wb._continuous_adopt(cid, stage, revised)

    if kind == 'note':
        revised = route_note(wb, cid, stage, vid, key, impact['reason'])
        if revised != vid:
            accept(revised)
    else:

        from .images import REGION_GUIDE, repair_regions

        def validate(answer):
            if (
                isinstance(answer, dict)
                and type(answer.get('needsRevision')) is bool
                and isinstance(answer.get('reason'), str)
                and answer['reason'].strip()
            ):
                if kind == 'asset' and answer['needsRevision'] and 'regions' in answer:
                    try:
                        repair_regions(answer['regions'])
                    except ValueError as exc:
                        return [str(exc)]
                return []
            return ['说明是否需要修改和具体依据']

        token = f'{cid}:impact-image:{impact_id}'
        prepared = run['cursor'].get('images', {}).get(key, {}).get('localImageRepair', {})
        if kind == 'asset' and prepared.get('token') == token:
            answer = prepared['judgment']
        else:
            prepared = {}
            answer, _ = wb._continuous_bounded_json(
                cid,
                '局部采用后的核对',
                impact_id,
                '核对当前上游变化是否影响这份已采用图片或本段稿。只核实所给卡片、对应动作与实际引用。'
                '回复 {"needsRevision":true或false,"reason":"指出图或本段的具体依据和必要改法"}。'
                + (REGION_GUIDE if kind == 'asset' else ''),
                dict(
                    packet,
                    changedCards=changes,
                    changedNotes=pn.model_value(note_changes),
                    version=vid,
                    target=key,
                ),
                validate,
                stage=stage,
            )
        if answer['needsRevision']:
            if kind == 'asset':
                need = wb._need(eid, key)
                if not prepared:
                    base = need['adopted_version_id']
                    marked = (answer.get('regions') and base in need['candidates']
                              and key in packet.get('references', {}).get(base, {}).get('cards', []))
                    prompt = wb._reviewed_image_prompt(
                        cid,
                        eid,
                        key,
                        need['image_prompt'] or need['description'],
                        dict(instruction=answer['reason'], changedCards=changes),
                        '局部修图' if marked else '局部修改',
                    )
                    prepared = dict(
                        token=token,
                        prompt=prompt,
                        previous=need['adopted_version_id'],
                        revision=need['revision'],
                        candidates=need['candidates'],
                        judgment=answer,
                        markupRegions=answer['regions'] if marked else None,
                    )
                    wb._image_state(cid, key, localImageRepair=prepared)
                if wb._image_state(cid, key).get('epoch') != token:
                    wb.set_asset_need(
                        eid,
                        key,
                        prepared['revision'],
                        'generate',
                        token,
                        prompt=prepared['prompt'],
                        continuous_id=cid,
                    )
                    wb._image_state(
                        cid,
                        key,
                        retiredCandidates=prepared['candidates'],
                        attempts=[],
                        assessedRevision=None,
                        epoch=token,
                    )
                if not wb._continuous_images(cid, only_keys={key}):
                    return False
                wb._episode_image_review(cid,eid,[wb._need(eid,key)])
                replacement = wb._need(eid, key)['adopted_version_id']
                previous = prepared['previous']
                plan = wb._continuous_art(eid, 'plan')
                if previous and replacement and previous != replacement and plan and plan['adopted_version_id']:
                    wb._continuous_cursor(
                        cid,
                        reviewReplacements={
                            **wb._continuous_record(cid)['cursor'].get('reviewReplacements', {}),
                            previous: replacement,
                        },
                    )
                    wb._apply_review_replacements(cid, eid)
            elif stage == 'plan':
                revised = ordered_revision(
                    wb, cid, eid, stage, vid, answer['reason'], [key], None, 'impact:' + impact_id
                )
                accept(revised)
            else:
                revised = wb._continuous_prompt_revision(cid, vid, {key}, answer['reason'])
                accept(wb._continuous_prompt_checks(cid, revised))
    wb.resolve_impact(impact_id, f'{cid}:settle-local:{impact_id}')
    return True


def merge_untouched_reminder_where_ids(stage, original_doc, current_doc, scope):
    """Preserve untouched segments'/cards' valid whereIds from pre-revision base unless explicitly obsolete."""
    rem_scope = dict(scope)
    if not isinstance(original_doc, dict) or rem_scope.get('field') != NOTES:
        return rem_scope
    siblings = [r for r in original_doc.get(NOTES,[]) if isinstance(r,dict) and r.get('id')==scope.get('id')]
    expected = scope.get('expectedResponse') or {}
    matching = [r for r in siblings if r.get('owner') == expected.get('owner',stage)]
    named = set(scope.get('whereIds') or []) | set(scope.get('obsoleteWhereIds') or [])
    selected = [r for r in matching if noteitems.locations(r).intersection(named)]
    orig_resp = selected[0] if len(selected)==1 else matching[0] if len(matching)==1 else None
    if not orig_resp:
        return rem_scope
    try:
        orig_locs = pn.normalize_where_ids(orig_resp)
    except ValueError:
        return rem_scope
    obsolete = set(rem_scope.get('obsoleteWhereIds') or [])
    kept = [loc for loc in orig_locs if loc not in obsolete]
    if isinstance(current_doc, dict):
        valid_ids = pn.identifiers(stage, current_doc)
        if valid_ids:
            kept = [loc for loc in kept if loc in valid_ids]
    merged = list(dict.fromkeys([*kept, *(rem_scope.get('whereIds') or [])]))
    if merged:
        rem_scope['whereIds'] = merged
    return rem_scope
