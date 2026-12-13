"""Ordinary 07. A paid order must match the exact text the expert saw."""
import json
import re

from . import imageorder, scriptlettering
from .db import connect, transaction
from .errors import Conflict, Rejected
from .intake import unique_pairs
from .storage import canonical, sha256_bytes
from .worksheet import CATEGORIES

CHECK = (
    '逐卡阅读 full（实际发给生图服务的全文），对照本图用途、剧本动作、已确认补充及原角色描述。'
    '剧情要求读到的英文必须逐字来自对应物件、位置和状态的剧本原文，不得发明、翻译、互换或遗漏。'
    '原角色外观、体型、服装与服装字样完整照录。无指定文字的图明确全图无字，有指定字样时其余位置无字。'
    '发现漏传、矛盾或擅加文字时只指出本卡具体问题和已有出处，不替作者编文案。'
)
RULING = (' imagePromptChecks 是本次一并审查的订单。' + CHECK +
          ' adopt 明确表示你已核对并通过列出的每份完整提示词。未通过必须 revise 点名有问题的卡，'
          '并用 approvedPromptKeys 数组列出本次已通过的其他卡号，后者不再复审。')
SCRIPT = (' 剧情要求观众读到的道具文字，核对对应场次动作是否已给出物件、状态和具体英文原文。'
          '缺失只处理剧本相关场次，不作为留给 07 的提醒，不代编文案。不改写导演的锁定导入稿。')


def active(wb, cid):
    from .continuous import production_position, PROGRESS
    record = wb._continuous_record(cid)
    return production_position(record['cursor']) <= PROGRESS.index('asset_design')


# These are spans of the existing order, never a replacement description.
# An actor mentioned in an action alone does not lock that action.
_WARDROBE = re.compile(r'胸前|胸口|衣服|衣襟|上衣|服装|衣袖|穿着|胸字|T-shirt|shirt|jersey', re.I)
_APPEARANCE = re.compile(r'外观|体型|体形|毛色|脸型|身形|发型|着装|衣着|眼睛|瞳色|短毛|长毛')

# An identity, garment or prop near the chest does not itself specify lettering.
# Require a literal inscription in a clothing clause, including unquoted standards
# such as “胸前白色MILO字样”. Keep the actual wording in its original description.
_GARMENT = re.compile(r'卫衣|工作衫|球衣|T恤|外套|制服|帽子|帽檐|帽面|衣背|后背|袖口|围裙|胸牌|hoodie|\bcap\b', re.I)
_INSCRIPTION = re.compile(
    r'(?:印着|印有|印上|绣着|绣有|写着|写有|保留|字样[为是：:]|胸字[为是：:]?)\s*[“「『"\x27]?[A-Za-z0-9]'
    r'|[A-Za-z0-9][A-Za-z0-9 .&\-]*[”」』"\x27]?\s*(?:字样|字母|文字|印字)'
    r'|(?:胸前|胸口|衣袖|帽檐|帽面|后背)\s*(?:[黑白红蓝黄绿]色)?\s*[“「『"\x27]?(?-i:[A-Z0-9]{2,})'
    r'|\b(?:reads|lettered|printed with|embroidered with)\s+[“"\x27]?[A-Za-z0-9]', re.I)


def _has_costume_text(context, raw):
    sources = [raw]
    # A prop can name its owner without showing the owner or their clothes.
    if context['card'].get('kind') in ('character', 'identity', 'costume', 'state'):
        for role in context['roles'].values():
            sources.extend((role.get('text'), role.get('detail')))
        for person in context['characters']:
            sources.extend(person.get(k) for k in ('identity', 'appearance', 'costume'))
    for source in sources:
        if not isinstance(source, str):
            continue
        for clause in re.split(r'[。；;，,\n]', source):
            if re.search(r'没有|不印|不写|不得|禁止|不含|不出现|无任何', clause):
                continue
            if (_WARDROBE.search(clause) or _GARMENT.search(clause)) and _INSCRIPTION.search(clause):
                return True
    return False


def role_passages(wb, db, eid, source):
    if not source:
        return []
    standards = wb._fixed_standards(db, eid)
    names = set(standards)
    for character in (wb._adopted_content(db, eid, 'characters') or {}).get('characters', []):
        names.update(str(character.get(k) or '').casefold() for k in ('id', 'name'))
    names.discard('')
    # Keep registered descriptions together, even when they span several sentences.
    passages = [r[k] for r in standards.values() for k in ('text','detail')
                if r.get(k) and r[k] in source]
    for part in re.split(r'(?<=[。！？；\n])', source):
        text = part.strip()
        if not text:
            continue
        if (_WARDROBE.search(text) or _APPEARANCE.search(text)
                or any(text.casefold().startswith(name+sep) for name in names for sep in ('：', ':'))):
            passages.append(text)
    return list(dict.fromkeys(passages))


def check_passages(passages, raw):
    if any(text not in raw for text in passages):
        raise ValueError('主要角色的原有描述、服装及其字样必须逐字保留，只修点名的画面要求')


def _context(wb, db, eid, card):
    key = card['id']
    try:
        text = scriptlettering.card_text(db, eid, card)
    except ValueError as exc:
        raise Rejected(f'{key}：{exc}') from exc
    role = (str(card.get('roleId') or '').casefold()
            if card.get('kind') in ('identity','character','state','costume') else '')
    raw = card.get('imagePrompt') or ''
    roles = {r['id']: r for name, r in wb._fixed_standards(db, eid).items()
             if name and (role == name or name in raw.casefold())}
    cast = wb._adopted_content(db, eid, 'characters') or {}
    characters = [person for person in cast.get('characters', []) if any(
        name and (role == name.casefold() or name.casefold() in raw.casefold())
        for name in (person.get('id'), person.get('name')) if isinstance(name, str))]
    return dict(key=key, characters=characters, card={k: card[k] for k in (
        'kind','title','name','description','roleId','stateId','sceneIds','dependsOn','imagePrompt'
    ) if k in card}, specified=text, roles=roles,
        scriptEvidence=scriptlettering.evidence(db, eid, card))


def _lettering(context, raw):
    items = [f"{i['object']}（{i['position']}）只写「{i['text']}」" for i in context['specified']]
    if _has_costume_text(context, raw):
        items.append('原角色描述中已指定的服装字样按原位置逐字保留，不添加新字样')
    if items:
        return '指定字样：' + '；'.join(items) + '。除上述指定位置外，画面无其他文字。'
    return '全图无字。' + ('站牌和广告位留白，' if '站牌' in raw or '公交站' in raw else '') + '画面无任何文字。'


def _proof(wb, db, cid, eid, card, raw, suffix, *, repair_source=None, inherited=None):
    context = _context(wb, db, eid, dict(card, imageText=inherited) if inherited else card)
    lettering = _lettering(context, raw)
    full = imageorder.assemble(raw, suffix, lettering=lettering)
    data = dict(eid=eid, key=card['id'], raw=raw, full=full, lettering=lettering,
                source=raw if repair_source is None else repair_source, context=context,
                recoveredCitation=bool(inherited))
    return dict(data, cid=cid, basis=sha256_bytes(canonical(data)))


def _receipt(db, proof):
    result = db.execute("SELECT result FROM command WHERE kind='image_prompt_approval' AND command_id=?",
                        ('image-prompt-approval:'+proof['basis'],)).fetchone()
    return json.loads(result[0]) if result else None


def _save(wb, proof, origin, reason):
    with transaction(wb.db_path) as db:
        wb._command(db, 'image-prompt-approval:'+proof['basis'], 'image_prompt_approval',
                    proof['basis'], lambda: dict(proof=proof, origin=origin, reason=reason))


def _current(db, eid, key):
    row = db.execute('''SELECT n.image_prompt,v.content FROM asset_need n
        JOIN version v ON v.id=n.source_version_id WHERE n.episode_id=? AND n.need_key=? AND n.removed=0''',
        (eid, key)).fetchone()
    if not row:
        raise imageorder.StaleProof(key)
    card = next((a for a in json.loads(row['content'])['assets'] if a['id'] == key), None)
    if not card:
        raise imageorder.StaleProof(key)
    return card, row['image_prompt']


def valid(wb, db, proof):
    """Re-check the live source, without tying approval to unrelated worksheet revisions."""
    if not proof.get('basis') or not proof.get('cid'):
        return False
    receipt = _receipt(db, proof)
    if not receipt or dict(receipt['proof'], cid=proof['cid']) != proof:
        return False
    try:
        card, raw = _current(db, proof['eid'], proof['key'])
        if proof.get('recoveredCitation') and not card.get('imageText'):
            card = dict(card, imageText=proof['context']['specified'])
        return (raw == proof['source'] and _context(wb, db, proof['eid'], card) == proof['context']
                and _lettering(proof['context'], proof['raw']) == proof['lettering'])
    except (Rejected, imageorder.StaleProof):
        return False


def materials(proof):
    return dict(proof['context'], full=proof['full'])


def for_ruling(wb, cid, eid, version, material):
    if not active(wb, cid):
        return {}
    edits = [p['edit'] for p in [material, *material.get('otherPendingEdits', [])] if p.get('edit')]
    only = {e['id'] for e in edits if e.get('field') == 'assets'}
    result = {}
    suffix = None
    with connect(wb.db_path) as db:
        for card in version['content']['assets']:
            key, raw = card['id'], card.get('imagePrompt')
            if (not raw or not raw.strip() or (edits and key not in only)
                    or card.get('libraryEntryId') or card.get('sourceMode') == 'uploaded_original'
                    or card.get('evidenceStatus') == 'provided'):
                continue
            if (CATEGORIES.get(card['kind']) == 'identity' and card.get('roleId')
                    and wb._resolve_fixed_role_id(db, eid, card['roleId'])):
                continue
            if suffix is None:
                suffix = imageorder.guidance(wb, eid)[1]
            proof = _proof(wb, db, cid, eid, card, raw, suffix)
            prior = _receipt(db, proof)
            if not prior or prior['origin'].get('version') == version['id']:
                result[key] = proof
    return result


def approved(proofs, answer):
    if answer['action'] == 'adopt':
        return set(proofs)
    edits = answer.get('localEdit') or []
    if isinstance(edits, dict):
        edits = [edits]
    rejected = {e.get('id') for e in edits if e.get('field') == 'assets'}
    rejected.update(answer.get('assetIds') or [])
    return set(answer.get('approvedPromptKeys') or []) - rejected


def record_ruling(wb, proofs, answer, vid, basis):
    for key in approved(proofs, answer):
        _save(wb, proofs[key], dict(version=vid, judgment=basis), answer['reason'])


def prompt_task(wb, eid, stage, instruction, *, command_id, bounded_judgment, **kwargs):
    """Resume the original read-only order, including a rejection or a pending run.

    Its command identifies the exact proof, writer materials or parent correction.
    A later worksheet revision belongs only to a newly created task.
    """
    if stage == 'asset_design':
        with connect(wb.db_path) as db:
            prior = db.execute("""SELECT c.result,r.manifest_relpath,r.input_hash FROM command c
                JOIN run r ON r.id=json_extract(c.result,'$.runId') JOIN task t ON t.id=r.task_id
                WHERE c.command_id=? AND c.kind='create_task' AND t.episode_id=? AND t.stage=?""",
                (command_id, eid, stage)).fetchone()
        if prior:
            manifest, digest = wb.store.load_manifest(prior['manifest_relpath'])
            expected = sha256_bytes(canonical(bounded_judgment['materials']))
            if (digest != prior['input_hash'] or manifest.get('judgmentKind') != bounded_judgment['kind']
                    or not any(i['role']=='judgment_materials' and i['sha256']==expected for i in manifest['inputs'])):
                raise Conflict('已保存的审词或改词任务与本图依据不符')
            return json.loads(prior['result'])
    return wb.create_task(eid, stage, instruction, command_id=command_id,
                          bounded_judgment=bounded_judgment, **kwargs)


def _ask(wb, cid, proof):
    """Independent per-card receipts avoid using the shared writing queue in parallel workers."""
    eid = proof['eid']
    instruction = ('07 付费前逐卡核对。' + CHECK +
                   ' 只提交 JSON 对象，action 为 approve 或 revise，reason 给出具体依据。'
                   ' 若旧卡漏传了本图的剧本原文，选 revise，附 imageText 数组，逐条用 sceneId、object、position、text'
                   ' 引用已有物件、位置和完整原文。不得假设、代拟或翻译。没有原文时不能批准自行拟写的文字。')
    data = dict(imagePromptCheck=materials(proof))
    previous = None
    for attempt in range(2):
        wb._continuous_checkpoint(cid)
        job = prompt_task(wb, eid, 'asset_design', instruction, discussion_only=True,
            workspace_revision=wb._continuous_art(eid, 'asset_design')['revision'],
            creation_role='expert', executor=dict(create=wb.episode_expert(eid)),
            correction_of=previous, bounded_judgment=dict(kind='image_prompt_check', materials=data),
            command_id=f"{cid}:image-prompt-check:{proof['basis']}:{attempt}")
        actual = wb._continuous_run_direct(cid, job['runId'])
        reply = json.loads((wb.store.run_dir(actual)/'result.json').read_text())['reply']
        try:
            answer = json.loads(reply, object_pairs_hook=unique_pairs)
        except (ValueError, TypeError):
            answer = None
        if (isinstance(answer, dict) and answer.get('action') in ('approve','revise')
                and isinstance(answer.get('reason'), str) and answer['reason'].strip()
                and not (answer.get('imageText') and answer['action'] != 'revise')):
            return answer, actual
        with connect(wb.db_path) as db:
            used = db.execute('SELECT format_attempts FROM run WHERE id=?', (actual,)).fetchone()[0]
        if used:
            break  # channel parsing and the business decision share one correction
        previous = actual
        data.update(previousReply=reply, formatErrors=['需明确 approve 或 revise 及非空理由'])
    raise Rejected('本卡的出图全文未收到有效的专家决定')


def ensure(wb, cid, need, raw, *, repair=False, prefix=''):
    if not repair and not active(wb, cid):
        return None
    eid, key = need['episode_id'], need['need_key']
    inherited = None
    for attempt in range(2):
        with connect(wb.db_path) as db:
            card, current = _current(db, eid, key)
            if current != need['image_prompt']:
                raise imageorder.StaleProof(key)
            proof = _proof(wb, db, cid, eid, card, raw, imageorder.guidance(wb, eid)[1],
                           repair_source=current if repair else None, inherited=inherited)
            if _receipt(db, proof):
                return proof
        answer, rid = _ask(wb, cid, proof)
        if answer['action'] == 'approve':
            _save(wb, proof, dict(runId=rid), answer['reason'])
            return proof
        if attempt:
            break
        if answer.get('imageText') and not card.get('imageText'):
            # An old order may lack its scene reference. Only the script can supply words.
            # Rebuild the exact cited wording and submit the assembled order for approval.
            inherited = answer['imageText']
            continue
        # Preserve any base-image instructions outside the writer's editable body.
        raw = prefix + wb._reviewed_image_prompt(cid, eid, key, raw.removeprefix(prefix),
            [dict(reason=answer['reason'], evidence=proof['context'])], '仅修本卡未通过的生图要求，指定字样逐字照录')
        if raw == proof['raw']:
            break
    raise Rejected(f"素材「{key}」的实际出图全文未通过：{answer['reason']}")
