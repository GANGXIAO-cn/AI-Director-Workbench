"""Ordinary 07. A paid order must match the exact text the expert saw."""
import json
import re

from . import fixedimage, imageorder, scriptlettering
from .db import connect, transaction
from .errors import Conflict, Rejected
from .intake import unique_pairs
from .officialh3 import QUOTED_LITERAL
from .storage import canonical, sha256_bytes
from .worksheet import CATEGORIES

CHECK = (
    '逐卡阅读 full（实际发给生图服务的全文），对照本图用途、剧本动作、已确认补充及原角色描述。'
    '剧情要求读到的英文必须逐字来自对应物件、位置和状态的剧本原文，不得发明、翻译、互换或遗漏。'
    '固定原文只作依据，不审不改。只审变化、事件、构图、错图和文字。逐项意见用 findings 数组，每项给出 target 和 reason，target 取 fixed、change、event、reference 或 lettering。修改意见须列全。只有确认其余内容通过才填 editableApproved 为 true。'
    '不要把未复述外观当作遗漏。保留指定服装字样。非固定角色外观仍照录。无指定文字的图明确全图无字，有指定字样时其余位置无字。'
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
_APPEARANCE = re.compile(r'外观|体型|体形|毛色|毛发|脸型|身形|发型|着装|衣着|眼睛|瞳色|短毛|长毛')
_CLOTHING = re.compile(r'围巾|卫衣|工作衫|球衣|T恤|外套|制服|围裙|上衣|衣服')
_PHRASE_END = re.compile(
    r'[。！？；;，,、\n]|(?=(?:并|同时)?(?:双手|手|前爪)?(?:背着|拿着|握着|提着|拎着|举着|高举|手持|手举|手拿))')
_CONTINUED_INSCRIPTION = re.compile(r'\s*(?:上面|其上|表面|正面|背面)?(?:印着|印有|印上|绣着|绣有|写着|写有)')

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
        for clause in _phrases(source):
            if re.search(r'没有|不印|不写|不得|禁止|不含|不出现|无任何', clause):
                continue
            if (_WARDROBE.search(clause) or _GARMENT.search(clause)) and _INSCRIPTION.search(clause):
                return True
    return False


def _phrases(source):
    # Keep punctuation and verbs inside literal inscriptions. Only the offsets
    # come from the masked string; every protected span is copied from the source.
    masked = QUOTED_LITERAL.sub(lambda m: ' ' * len(m[0]), source)
    start = 0
    for boundary in _PHRASE_END.finditer(masked):
        if boundary[0] in ('，', ',', '、') and _CONTINUED_INSCRIPTION.match(masked, boundary.end()):
            prior = masked[start:boundary.start()]
            if _CLOTHING.search(prior) or _WARDROBE.search(prior) or _GARMENT.search(prior):
                continue
        yield source[start:boundary.start()].strip()
        start = boundary.end()
    yield source[start:].strip()


def role_passages(wb, db, eid, source, *, card=None, objects=()):
    if not source:
        return []
    standards = wb._fixed_standards(db, eid, image_prompt=source)
    if card and fixedimage.role(standards, card, objects):
        return []  # The original identity image and standard text are assembled separately.
    names = set(standards)
    # Registered appearance and wardrobe are indivisible. An identity biography
    # or a card description can also contain props, actions and story details.
    passages = [r[k] for r in standards.values() for k in ('text','detail','detailEn','en')
                if r.get(k) and r[k] in source]
    for character in (wb._adopted_content(db, eid, 'characters') or {}).get('characters', []):
        names.update(str(character.get(k) or '').casefold() for k in ('id', 'name'))
        for field in ('appearance', 'costume'):
            literal = character.get(field)
            if isinstance(literal, str) and literal.strip() and literal in source:
                passages.append(literal)
    names.discard('')
    # Legacy free prose can describe several people and their current actions
    # in one sentence. Never freeze the other clauses because one mentions fur.
    for text in _phrases(source):
        if not text:
            continue
        clothing = _CLOTHING.search(text)
        if (clothing or _WARDROBE.search(text) or _APPEARANCE.search(text)
                or (_GARMENT.search(text) and _INSCRIPTION.search(text))
                or any(text.casefold().startswith(name+sep) for name in names for sep in ('：', ':'))):
            # In free prose a second action can be inserted between a garment
            # and its wearer. Keep the garment verbatim, including any inscription.
            if (clothing and text[clothing.end():].startswith('的') and not _INSCRIPTION.search(text)
                    and not _APPEARANCE.search(text[clothing.end():])):
                text = text[:clothing.end()]
            if not any(text in literal for literal in passages):
                passages.append(text)
    return list(dict.fromkeys(passages))


class RoleTextChanged(ValueError):
    """The reply parsed, but it changed a protected appearance span."""


class Unapproved(Rejected):
    """There is no approved order for this card, even after its local correction."""

    def __init__(self, reason, run_id):
        super().__init__(reason)
        self.run_id = run_id


def execute_prompt(wb, cid, rid, *, stage='asset_design'):
    try:
        return wb._continuous_run_direct(cid, rid)
    except Rejected as exc:
        if stage != 'asset_design':
            raise
        raise Unapproved(str(exc), rid) from exc


def check_passages(passages, raw):
    missing = [text for text in passages if text not in raw]
    if missing:
        raise RoleTextChanged('角色外观、服装及其字样必须逐字保留。请在原位置保留：'
                              + '、'.join(f'「{s}」' for s in missing) + '。只修点名的画面要求。')


def _context(wb, db, eid, card, objects=None, *, image_prompt=""):
    key = card['id']
    try:
        text = scriptlettering.card_text(db, eid, card)
    except ValueError as exc:
        raise Rejected(f'{key}：{exc}') from exc
    role = (str(card.get('roleId') or '').casefold()
            if card.get('kind') in ('identity','character','state','costume') else '')
    raw = card.get('imagePrompt') or ''
    # A prop-only state can carry its owner's roleId, or even name them in
    # the brief. Neither the portrait nor the owner's chest lettering belongs on it.
    if objects is None:
        objects = fixedimage.worksheet_objects(db, eid, card)
    standards = {} if key in objects else wb._fixed_standards(db, eid, image_prompt=image_prompt)
    fixed = fixedimage.role(standards, card, objects)
    roles = {r['id']: r for name, r in standards.items()
             if name and (role == name or name in raw.casefold())}
    if fixed:
        roles = {fixed['id']: fixed}
    cast = {} if key in objects else wb._adopted_content(db, eid, 'characters') or {}
    characters = [person for person in cast.get('characters', []) if any(
        name and (role == name.casefold() or name.casefold() in raw.casefold())
        for name in (person.get('id'), person.get('name')) if isinstance(name, str))]
    return dict(key=key, characters=characters, **({'fixedRole':fixed['id']} if fixed else {}), card={k: card[k] for k in (
        'kind','title','name','description','roleId','stateId','sceneIds','dependsOn','imagePrompt'
    ) if k in card}, specified=text, roles=roles,
        scriptEvidence=scriptlettering.evidence(db, eid, card))


def costume_inscriptions(fixed):
    if fixed and fixed.get("paired") and (_WARDROBE.search(fixed["text"]) or _GARMENT.search(fixed["text"])):
        if _INSCRIPTION.search(fixed["text"]) or re.search(
                r"(?:印|绣|写)(?:有|着|上)(?:[黑白红蓝黄绿]色)?[“「『\"]?[A-Za-z0-9]",fixed["text"]):
            return ["按开头定稿保留原位置的服装字样"]
    return [part.strip() for part in re.split(r'[。；;，,\n]', fixed.get('detail') or '')
            if (_WARDROBE.search(part) or _GARMENT.search(part)) and _INSCRIPTION.search(part)] if fixed else []


def _lettering(context, raw, *, legacy=False):
    # Each citation was checked separately. Only the instruction on this image is shared.
    items, seen = [], set()
    for item in context['specified']:
        requirement = canonical({k: v for k, v in item.items() if k != 'sceneId'})
        if not legacy and requirement in seen:
            continue
        seen.add(requirement)
        items.append(f"{item['object']}（{item['position']}）只写「{item['text']}」")
    inscriptions = costume_inscriptions(fixedimage.from_context(context))
    if inscriptions:
        items.extend(inscriptions)
    elif _has_costume_text(context, raw):
        items.append('原角色描述中已指定的服装字样按原位置逐字保留，不添加新字样')
    if items:
        return '指定字样：' + '；'.join(items) + '。除上述指定位置外，画面无其他文字。'
    return '全图无字。' + ('站牌和广告位留白，' if '站牌' in raw or '公交站' in raw else '') + '画面无任何文字。'


def _corrected_context(db, eid, card, context, citations):
    try:
        proposed = scriptlettering.card_text(db, eid, dict(card, imageText=citations))
    except ValueError as exc:
        raise Rejected(f"{card['id']}：{exc}") from exc
    # Extending who holds a ticket must not silently replace its words with
    # another object's inscription from the same scene.
    supplied = {(i['sceneId'], i['text']) for i in proposed}
    if any((i['sceneId'], i['text']) not in supplied for i in context['specified']):
        raise Rejected(f"{card['id']}：补充位置时须保留本图已引用的剧本原文")
    return dict(context, specified=proposed)


def _proof(wb, db, cid, eid, card, raw, suffix, *, repair_source=None, inherited=None, objects=None):
    context = _context(wb, db, eid, card, objects, image_prompt=raw)
    source_text = context['specified']
    if inherited:
        context = _corrected_context(db, eid, card, context, inherited)
    lettering = _lettering(context, raw)
    full = imageorder.assemble(raw, suffix, lettering=lettering, context=context)
    data = dict(eid=eid, key=card['id'], raw=raw, full=full, lettering=lettering,
                source=raw if repair_source is None else repair_source, context=context,
                recoveredCitation=bool(inherited))
    if inherited and source_text:
        data['sourceSpecified'] = source_text
    return dict(data, cid=cid, basis=sha256_bytes(canonical(data)))


def _receipt(db, proof):
    result = db.execute("SELECT result FROM command WHERE kind='image_prompt_approval' AND command_id=?",
                        ('image-prompt-approval:'+proof['basis'],)).fetchone()
    return json.loads(result[0]) if result else None


def _save(wb, proof, origin, reason, *, citation_basis=None):
    with transaction(wb.db_path) as db:
        wb._command(db, 'image-prompt-approval:'+proof['basis'], 'image_prompt_approval',
                    proof['basis'], lambda: dict(proof=proof, origin=origin, reason=reason))
        if citation_basis:
            # The worksheet keeps the corrected prompt, the adopted card keeps its
            # original citations. Bind their approved combination without editing either.
            wb._command(db, 'image-prompt-citations:'+citation_basis, 'image_prompt_citations',
                        proof['basis'], lambda: proof['context']['specified'])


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
        if proof.get('recoveredCitation'):
            if scriptlettering.card_text(db, proof['eid'], card) != proof.get('sourceSpecified', []):
                return False
            card = dict(card, imageText=proof['context']['specified'])
        return (raw == proof['source'] and _context(wb, db, proof['eid'], card, image_prompt=proof['raw']) == proof['context']
                and (_lettering(proof['context'], proof['raw']) == proof['lettering']
                     or _lettering(proof['context'], proof['raw'], legacy=True) == proof['lettering']))
    except (Rejected, ValueError, imageorder.StaleProof):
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
    objects = fixedimage.object_states(version['content']['assets'])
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
            proof = _proof(wb, db, cid, eid, card, raw, suffix, objects=objects)
            prior = _receipt(db, proof)
            if not prior or prior['origin'].get('version') == version['id']:
                result[key] = proof
    return result


def editable_ruling(answer, *, decision="approve"):
    """Only an explicit expert approval can release the rest of a reviewed order."""
    findings = answer.get("findings")
    if not isinstance(findings,list) or not findings or not all(isinstance(x,dict) and
            x.get("target") in {"fixed","change","event","reference","lettering"} and
            isinstance(x.get("reason"),str) and x["reason"].strip() for x in findings):
        return answer
    valid = [x for x in findings if x["target"]!="fixed"]
    if valid:
        result = dict(answer,findings=valid,reason="；".join(x["reason"] for x in valid))
        if all(x.get("id") for x in valid):
            ids = {x["id"] for x in valid}
            if isinstance(answer.get("localEdit"),list):
                result["localEdit"]=[x for x in answer["localEdit"] if x.get("id") in ids and x.get("target")!="fixed"]
            if answer.get("assetIds"):
                result["assetIds"]=[k for k in answer["assetIds"] if k in ids]
        return result
    if answer.get("editableApproved") is True and not answer.get("imageText"):
        return dict(answer, action=decision,findings=[],localEdit=[],assetIds=[],reason="专家已通过全部可修改内容，固定原文保持不变")
    return answer


def ruling_conflicts(wb, proofs, answer):
    """Reject a provably impossible order in the existing expert turn, before any writer is sent."""
    if answer.get("action") != "revise" or not isinstance(answer.get("findings"), list):
        return []
    problems = []
    for finding in answer["findings"]:
        if not isinstance(finding, dict):
            continue
        key = finding.get("id") or (next(iter(proofs)) if len(proofs) == 1 else None)
        if finding.get("target") == "fixed":
            if answer.get("editableApproved") is not True:
                problems.append(f"{key or '本次清单'} 的固定原文不可改。请保留原文，列清仍需修改的位置，"
                                "核对其余内容后明确哪些已通过。")
            continue
        quote = finding.get("removeText")
        if not isinstance(quote, str) or not quote.strip():
            continue
        if not isinstance(key, str) or key not in proofs:
            problems.append(f"请指定要删改「{quote}」的实审素材卡")
            continue
        proof = proofs[key]
        raw = proof["raw"]
        if raw.count(quote) != 1:
            problems.append(f"{key} 无法唯一定位删改原句「{quote}」，请逐字点名该处原文")
            continue
        with connect(wb.db_path) as db:
            locked = role_passages(wb, db, proof["eid"], raw, card=proof["context"]["card"])
        offset = raw.index(quote)
        for text in locked:
            start = raw.index(text)
            if start < offset + len(quote) and offset < start + len(text):
                problems.append(f"{key} 要删改的「{quote}」与必须逐字保留的「{text}」重叠。请保留原文，"
                                "只调整可改的画面要求，无法兼顾时说明限制。")
                break
    return problems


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


def prompt_task(wb, eid, stage, instruction, *, command_id, bounded_judgment, cid=None, **kwargs):
    """Resume the original read-only order, including a rejection or a pending run.

    Its command identifies the exact proof, writer materials or parent correction.
    A later worksheet revision belongs only to a newly created task.
    """
    if stage == 'asset_design':
        with connect(wb.db_path) as db:
            if cid:
                # One explicit retry belongs to the failed check/repair only.
                # Keep the other decisions and orders, even for the same card.
                retries = db.execute("SELECT json_extract(cursor,'$.imagePromptRetries') FROM continuous_run WHERE id=?",
                                     (cid,)).fetchone()
                resumed = json.loads(retries[0]).get(command_id) if retries and retries[0] else None
                if resumed:
                    command_id = resumed.get('command') or command_id + ':manual-recheck'
                    kwargs.update(correction_of=resumed['runId'], executor=dict(create=resumed['selection']))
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
                   ' 要删改特定原文时，在对应 finding 的 removeText 中逐字引用唯一位置。'
                   ' 只提交 JSON 对象，action 为 approve 或 revise，reason 给出具体依据。'
                   ' 若旧卡漏传剧本原文或只覆盖部分物件，选 revise，附本图完整 imageText 数组，逐条用 object、position、text'
                   ' 引用已有物件、位置和完整原文。若还要修改画面，在 findings 中另列 change、event 或 reference 意见交给作者。'
                   '场号由工作台匹配，仅多场同文时用 sceneId 区分实际出处。不得假设、代拟或翻译。没有原文时不能批准自行拟写的文字。')
    data = dict(imagePromptCheck=materials(proof))
    previous = None
    for attempt in range(2):
        wb._continuous_checkpoint(cid)
        job = prompt_task(wb, eid, 'asset_design', instruction, cid=cid, discussion_only=True,
            workspace_revision=wb._continuous_art(eid, 'asset_design')['revision'],
            creation_role='expert', executor=dict(create=wb.episode_expert(eid)),
            correction_of=previous, bounded_judgment=dict(kind='image_prompt_check', materials=data),
            command_id=f"{cid}:image-prompt-check:{proof['basis']}:{attempt}")
        actual = execute_prompt(wb, cid, job['runId'])
        reply = json.loads((wb.store.run_dir(actual)/'result.json').read_text())['reply']
        try:
            answer = json.loads(reply, object_pairs_hook=unique_pairs)
        except (ValueError, TypeError):
            answer = None
        problems = []
        if (isinstance(answer, dict) and answer.get('action') in ('approve','revise')
                and isinstance(answer.get('reason'), str) and answer['reason'].strip()
                and isinstance(answer.get('findings', []), list)
                and not (answer.get('imageText') and answer['action'] != 'revise')):
            problems = ruling_conflicts(wb, {proof["key"]: proof}, answer)
            if not problems:
                return editable_ruling(answer), actual
        with connect(wb.db_path) as db:
            used = db.execute('SELECT format_attempts FROM run WHERE id=?', (actual,)).fetchone()[0]
        if used:
            break  # channel parsing and the business decision share one correction
        previous = actual
        data.update(previousReply=reply, formatErrors=problems or ['需明确 approve 或 revise 及非空理由'])
    detail = '：' + '；'.join(problems) if problems else ''
    raise Unapproved('本卡的出图全文未收到有效的专家决定' + detail, actual)


def ensure(wb, cid, need, raw, *, repair=False, prefix=''):
    if not repair and not active(wb, cid):
        return None
    eid, key = need['episode_id'], need['need_key']
    inherited = None
    rid = None
    rejected_full = None
    for attempt in range(2):
        with connect(wb.db_path) as db:
            card, current = _current(db, eid, key)
            if current != need['image_prompt']:
                raise imageorder.StaleProof(key)
            suffix = imageorder.guidance(wb, eid)[1]
            source = current if repair else None
            try:
                proof = _proof(wb, db, cid, eid, card, raw, suffix, repair_source=source)
            except Rejected as exc:
                raise Unapproved(str(exc), rid) from exc
            citation_basis = None
            if not inherited and _receipt(db, proof):
                return proof
            if not inherited:
                saved = db.execute("SELECT result FROM command WHERE kind='image_prompt_citations' AND command_id=?",
                                   ('image-prompt-citations:'+proof['basis'],)).fetchone()
                if saved:
                    inherited = json.loads(saved[0])
            if inherited:
                citation_basis = proof['basis']
                try:
                    proof = _proof(wb, db, cid, eid, card, raw, suffix, repair_source=source, inherited=inherited)
                except Rejected as exc:
                    raise Unapproved(str(exc), rid) from exc
                if proof['full'] == rejected_full:
                    break  # Identical cited text is not a correction to a rejected order.
                if _receipt(db, proof):
                    return proof
        answer, rid = _ask(wb, cid, proof)
        if answer['action'] == 'approve':
            _save(wb, proof, dict(runId=rid), answer['reason'], citation_basis=citation_basis)
            return proof
        if attempt:
            break
        rejected_full = proof['full']
        evidence = proof['context']
        if answer.get('imageText'):
            inherited = answer['imageText']
            if not any(isinstance(f, dict) and f.get('target') in ('change', 'event', 'reference')
                       for f in (answer.get('findings') or [])):
                continue
            # Send the writer the validated scope, not the inconsistent old one.
            with connect(wb.db_path) as db:
                if _current(db, eid, key) != (card, current):
                    raise imageorder.StaleProof(key)
                try:
                    evidence = _corrected_context(db, eid, card, evidence, inherited)
                except Rejected as exc:
                    raise Unapproved(str(exc), rid) from exc
        # Preserve any base-image instructions outside the writer's editable body.
        raw = prefix + wb._reviewed_image_prompt(cid, eid, key, raw.removeprefix(prefix),
            [dict(reason=answer['reason'], evidence=evidence)], '仅修本卡未通过的生图要求，指定字样逐字照录',
            unchanged_reason=answer['reason'])
    raise Unapproved(f"素材「{key}」的实际出图全文未通过：{answer['reason']}", rid)
