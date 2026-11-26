"""Single-item revisions in 07/08. Keep the writer's scope and its source evidence together."""
import json

from . import decisions, productionnotes as pn, prompts, supplements
from .db import dumps
from .errors import Conflict, Rejected
from .storage import canonical, sha256_bytes
from .worksheet import asset_product_code
from .methodpack import method_entries, dedupe_method_entries
from .materialcontext import material_context

VERSION_NOTE = '按点名条目局部修订'
NOTES = "productionNoteResponses"
INSTRUCTION = (
    '只改单张已有素材卡时，在 revise 决定附 localEdit={"field":"assets","id":"素材编号"}。'
    '正文已落实、只修一条提醒登记或责任分工时，附 localEdit={"field":"productionNoteResponses",'
    '"id":"提醒编号","whereIds":["需核对的卡、段或镜号"]}。正文缺动作或图错绑时派回对应正文或引用。'
    '旧登记错指实际动作时另附 obsoleteWhereIds 和原因。新增引用的商品或素材依赖可用 productCodes、dependsOn 点名。需要新增、删除或改多项时仍按实际范围返修。'
)


def index(items):
    return {item['id']: item for item in items if isinstance(item, dict) and isinstance(item.get('id'), str)}


def validate_scope(stage, scope, content, notes):
    if not isinstance(scope, dict) or stage not in ('asset_design', 'plan'):
        raise Rejected('局部修订需要 07 或 08 的具体范围')
    field, key = scope.get('field'), scope.get('id')
    if set(scope) - {'id', 'field', 'whereIds', 'sceneIds', 'productCodes', 'dependsOn', 'obsoleteWhereIds'}:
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
    if field != NOTES or key not in index(notes):
        raise Rejected('局部修订须指向底稿的素材卡或当前采用报告的制作提醒')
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
    key, field = scope['id'], scope['field']
    rows = [r for r in content.get(NOTES, []) if isinstance(r, dict)]
    assets = index(content.get('assets', []))
    old = next((r for r in rows if r.get('id') == key), {})
    locations = set(scope.get('whereIds', []))
    if field == NOTES:
        try:
            locations.update(pn.normalize_where_ids(old))
        except ValueError:
            pass
        note = index(notes)[key]
        scenes = set(note.get('sceneIds', []))
        related = [note]
    else:
        locations = {key}
        scenes = set(assets[key].get('sceneIds', []))
        ids = {r['id'] for r in rows if key in (r.get('whereIds') or [r.get('where')])}
        related = [n for n in notes if n['id'] in ids or scenes.intersection(n.get('sceneIds', []))]
    shots = [s for s in content.get('shots', []) if s['id'] in locations or s['segment'] in locations]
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
    breakdown = [s for s in script.get('breakdown', []) if s.get('sceneId') in scenes]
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
        for upstream in ('asset_design', 'acting'):
            doc = wb._adopted_content(db, eid, upstream) or {}
            assignments.extend(r for r in doc.get(NOTES, []) if r.get('id') == key)
    kickoff = wb._kickoff(db, eid)
    existing = {r.get('decision') for r in content.get('decisionNotes', [])}
    applicable = decisions.applicable_decisions(db, eid, stage)
    decision_rows = [
        dict(code=r['code'], text=r['text'], scope=r['scope_kind'], scenes=r['scenes'])
        for r in applicable
        if r['code'] not in existing or r['scope_kind'] == 'episode' or scenes.intersection(r['scenes'])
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
        responses=[old] if field == NOTES and old else [r for r in rows if r.get('id') in index(related)],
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
    for attempt in (2, 1):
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


def merge(content, updates, scope, data, report, stage):
    field, key = scope['field'], scope['id']
    rows = updates.get(field)
    # Older executors sometimes echo unchanged manuscript fields.
    other = {k for k, v in updates.items() if k != field and content.get(k) != v}
    decision_rows = content.get('decisionNotes', [])
    if field == 'assets' and 'decisionNotes' in other:
        submitted = updates['decisionNotes']
        allowed = {d['code'] for d in data['decisions']}
        if not isinstance(submitted, list) or any(not isinstance(r, dict) for r in submitted):
            raise ValueError('只能同步本卡适用的导演决定落点')
        submitted = [r for r in submitted if r.get('decision') in allowed]
        by_code = {r['decision']: r for r in submitted}
        if len(by_code) != len(submitted):
            raise ValueError('导演决定落点重复')
        kept = [by_code.pop(r['decision'], r) for r in decision_rows]
        content = dict(content, decisionNotes=kept + list(by_code.values()))
        other.discard('decisionNotes')
    if (
        other
        or not isinstance(rows, list)
        or len(rows) != 1
        or not isinstance(rows[0], dict)
        or rows[0].get('id') != key
    ):
        raise ValueError('只提交点名条目的完整一行：' + key)
    patch = dict(rows[0])
    if field == NOTES:
        patch['reportVersionId'] = report
        if patch.get('status') == 'applied':
            locations = pn.normalize_where_ids(patch)
            sources = index(data['cards'] + data['shots'])
            for seg in data['segments']:
                sources[seg['id']] = [seg, *(s for s in data['shots'] if s['segment'] == seg['id'])]
            evidence = patch.get('evidence')
            if not isinstance(evidence, list) or any(not isinstance(e, dict) for e in evidence):
                raise ValueError('已落实的每个位置须提供本稿准确引文')
            for loc in locations:
                if loc not in sources or not any(
                    e.get('whereId') == loc
                    and any(pn.contains_quote(t, e.get('quote')) for t in prose(sources[loc]))
                    for e in evidence
                ):
                    raise ValueError('缺少对应正文引文：' + loc)
            prior = index(content.get(field, [])).get(key, {})
            retained = set(prior.get('whereIds') or ([prior['where']] if prior.get('where') else []))
            dropped = retained.intersection(sources) - set(locations)
            if dropped - set(scope.get('obsoleteWhereIds', [])):
                raise ValueError('须保留本轮未点名更正的其他落实位置')
    items = content.get(field, [])
    result = [patch if r.get('id') == key else r for r in items]
    if key not in index(items):
        result.append(patch)
    return dict(content, **{field: result})


def local_manifest(wb, db, vid):
    r = db.execute(
        'SELECT r.manifest_relpath FROM version v JOIN run r ON r.id=v.source_run_id WHERE v.id=? AND v.note=?',
        (vid, VERSION_NOTE),
    ).fetchone()
    return wb.store.load_manifest(r[0])[0] if r else {}


def pending_edits(wb, db, vid, adopted):
    """A narrowed expert packet must cover the entire change since the last adoption."""
    edits = []
    while vid and vid != adopted:
        manifest = local_manifest(wb, db, vid)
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

    original, revised = (index(doc.get(NOTES, [])) for doc in (old, new))
    for key in original.keys() | revised.keys():
        was, now = original.get(key, {}), revised.get(key, {})
        if (was.get('owner'), was.get('status')) == (now.get('owner'), now.get('status')):
            if now.get('status') == 'applied':

                def places(row):
                    return set(row.get('whereIds') or ([row['where']] if row.get('where') else []))

                if places(was) != places(now) and stage == 'plan' and wb._adopted_content(db, eid, 'prompts'):
                    segments = {s['id']: s['segment'] for s in new.get('shots', [])}

                    def located(row):
                        return {segments.get(i, i) for i in places(row)}

                    for sid in located(now) ^ located(was):
                        add('prompts:segment:' + sid, '制作提醒 ' + key + ' 的分镜落实段已变化')
            continue
        for owner in {now.get('owner')} & ({'plan', 'prompts'} - {stage}):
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


def route_note(wb, cid, stage, vid, key, reason, inspected=()):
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
        if mode == 'upstream' and answer.get('stage') in data['upstreamStages']:
            return []
        ids = answer.get('whereIds')
        modes = ('record', 'body', 'reference', 'inspect') if stage == 'plan' else ('record', 'body', 'inspect')
        if (
            mode not in modes
            or not isinstance(ids, list)
            or any(not isinstance(i, str) or i not in allowed for i in ids)
        ):
            return ['选择 record/body 与有效落点，或 upstream 与原责任阶段']
        if mode in ('body', 'reference') and not ids:
            return ['正文缺失须点名对应卡、镜头或段']
        if mode == 'inspect' and not set(ids) - seen:
            return ['已提供这些位置的正文，请据此判断或点名尚未提供的位置']
        return []

    answer, basis = wb._continuous_bounded_json(
        cid,
        '单条制作提醒核对',
        vid + ':' + key + (':' + digest(sorted(inspected)) if inspected else ''),
        '只判断这一条制作提醒。依据实际正文、图片用途和导演要求判断。reply 提交 {mode,whereIds,reason,stage}。'
        '正文已落实或仅须登记转交用 record，点名准确位置与依据。只有旧登记指错动作时另填 obsoleteWhereIds 并解释。正文有错用 body，点名位置、错误和改法。08 正文正确、仅错绑图片用 reference。'
        '证据不足时用 inspect 点名要查看的其他位置。上游确有实质问题用 upstream 并给出原责任阶段和具体稿件依据。禁止仅凭编号认定动作成立。',
        dict(data, problem=reason),
        validate,
        stage=stage,
    )
    target = answer.get('stage') if answer['mode'] == 'upstream' else stage
    if target != stage:
        wb._continuous_problem(
            cid,
            answer['reason'],
            stage=target,
            repair_base=wb._continuous_art(eid, target)['adopted_version_id'],
            expert_revision=True,
        )
    ids = answer.get('whereIds', [])
    if set(ids) - seen:
        return route_note(wb, cid, stage, vid, key, reason, sorted(seen | set(inspected) | set(ids)))
    scope = dict(scope, whereIds=ids)
    if answer.get('obsoleteWhereIds'):
        scope['obsoleteWhereIds'] = answer['obsoleteWhereIds']
    segments = sorted(
        {s['segment'] for s in doc.get('shots', []) if s['id'] in ids}
        | {s['id'] for s in doc.get('segments', []) if s['id'] in ids}
    )
    if answer['mode'] == 'body':
        scope = dict(field='assets', id=ids[0]) if stage == 'asset_design' and len(ids) == 1 else None
    if answer['mode'] == 'reference':
        from . import referenceops, revisionreview

        shots = {s['id'] for s in doc['shots'] if s['id'] in ids or s['segment'] in ids}
        with connect(wb.db_path) as db:
            packet, candidates = referenceops.material(wb, db, eid, doc, shots)
        packet.update(
            problem=answer['reason'],
            shots=[s for s in doc['shots'] if s['id'] in shots],
            reminder=index(data['notes'])[key],
        )
        choice, _ = wb._continuous_bounded_json(
            cid,
            '提醒引用核对',
            vid + ':' + key,
            '检查实际图片，只纠正点名镜头的引用。已有引用可用时可 adopt 并说明理由。' + referenceops.INSTRUCTION,
            packet,
            lambda a: referenceops.validate(a, packet)
            or (
                []
                if a.get('reason')
                and (a.get('action') == 'adopt' or a.get('referenceOps') and a.get('manuscriptChange') is False)
                else ['给出局部换绑或沿用的依据']
            ),
            stage=stage,
        )
        if choice.get('referenceOps'):
            gate = wb.adoption_gate(vid)
            detail = dict(
                versionId=vid,
                decision='revise',
                segments=segments,
                review=gate.get('review'),
                acceptance=gate.get('revisionAcceptance'),
                referenceOps=referenceops.resolve(choice, candidates, doc),
                referenceBasis={s['id']: referenceops.shot_basis(s) for s in doc['shots']},
                manuscriptChange=False,
                referencePlanBase=wb._continuous_record(cid)['cursor']['base'].get(stage),
            )
            order = referenceops.record_order(wb, cid, vid, choice['reason'], detail)
            referenceops.apply(wb, cid, vid, order)
            review = revisionreview.prepare(wb, cid, stage, vid)
            if review:
                wb._stage_ruling(cid, stage, dict(id=vid, content=doc), wb.adoption_gate(vid), review)
    return ordered_revision(wb, cid, eid, stage, vid, answer['reason'], segments, scope, f'note:{key}:{basis}')


def ordered_revision(wb, cid, eid, stage, vid, reason, segments, scope, token):
    gate = wb.adoption_gate(vid)
    detail = dict(
        versionId=vid,
        decision='revise',
        segments=segments,
        review=gate.get('review'),
        acceptance=gate.get('revisionAcceptance'),
        localEdit=scope,
    )
    # A stable order also ties 08 acceptance to the correct first review.
    from .db import transaction, new_id

    with transaction(wb.db_path) as db:

        def record():
            oid = new_id()
            db.execute(
                'INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
                (oid, cid, eid, stage, 'expert_judgment', vid, reason, dumps(detail), wb.clock()),
            )
            return oid

        order = wb._command(
            db, f'{cid}:local-order:{vid}:{token}', 'local_order', [vid, reason, segments, scope], record
        )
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
    if len(keys) != 1 or not keys.issubset(index(basis['notes'])):
        return vid
    wb._continuous_problem(
        cid, '；'.join(p['message'] for p in problems), stage=stage, repair_base=vid, note_key=keys.pop()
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
        if kind == 'note':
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
        if stage == 'prompts':
            revised = wb._repair_prompt_notes(cid, vid)
            with connect(wb.db_path) as db:
                coverage = pn.coverage_status(
                    stage, wb._continuous_version(revised), pn.context(db, eid), coverage=True
                )
            if key in coverage['missing']:
                upstream = next(
                    (
                        r
                        for r in wb._continuous_record(cid)['cursor'].get('upstreamNoteRepair', [])
                        if r['id'] == key
                    ),
                    None,
                )
                owner = upstream['owner'] if upstream else coverage['owners'][key]
                wb._continuous_problem(
                    cid,
                    (upstream or {}).get('reason') or impact['reason'],
                    stage=owner,
                    repair_base=wb._continuous_art(eid, owner)['adopted_version_id'],
                    note_key=key if owner in ('asset_design', 'plan') else None,
                )
        else:
            revised = route_note(wb, cid, stage, vid, key, impact['reason'])
        if revised != vid:
            accept(revised)
    else:

        def validate(answer):
            if (
                isinstance(answer, dict)
                and type(answer.get('needsRevision')) is bool
                and isinstance(answer.get('reason'), str)
                and answer['reason'].strip()
            ):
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
                '回复 {"needsRevision":true或false,"reason":"指出图或本段的具体依据和必要改法"}。',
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
                    prompt = wb._reviewed_image_prompt(
                        cid,
                        eid,
                        key,
                        need['image_prompt'] or need['description'],
                        dict(instruction=answer['reason'], changedCards=changes),
                        '局部修改',
                    )
                    prepared = dict(
                        token=token,
                        prompt=prompt,
                        previous=need['adopted_version_id'],
                        revision=need['revision'],
                        candidates=need['candidates'],
                        judgment=answer,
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
    orig_resp = next(
        (item for item in (original_doc.get(NOTES) or [])
         if isinstance(item, dict) and item.get('id') == rem_scope.get('id')),
        None,
    )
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
