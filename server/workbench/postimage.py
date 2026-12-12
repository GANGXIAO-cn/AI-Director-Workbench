"""Post-generation scope of ordinary expert 07. Never rewrite a script or an order."""
import re

from .storage import sha256_bytes


SCOPE = (
    '07 独立素材不核对画面文字。无论有无、拼写、语言、位置或字样如何，均不作为问题，'
    '不列入观察限制、降级、退图、换图或修图依据。仍核对角色身份、服装款式、肢体、道具本体、结构和用途。'
    '如有问题，只写具体的非文字缺陷。08 九宫格按原范围核对。'
)
RETAIN = '文字偏差不影响采用，沿用当前图版。未核验成图文字。'


def visual_methods(entries):
    """Project the shared method only for expert 07 and freeze the actual delivered bytes."""
    result = []
    for entry in entries:
        if entry.get('role') == 'method' and entry.get('name') == 'image_assess.md':
            text = entry['text'].replace('原服装文字', '服装款式').replace('微小文字与装饰偏差', '装饰偏差')
            source = dict(entry['methodSource'], sha256=sha256_bytes(text.encode()), scope='expert07')
            entry = dict(entry, text=text, methodSource=source)
        result.append(entry)
    return result


# Older writers put lettering and physical instructions in the same sentence.
# Match complete, explicit lettering clauses only. An unknown clause stays in
# the visual review, even when it names an object carrying letters.
_SEPARATORS = re.compile(r'[，,。；;、\n]|并且|同时|以及|[且和与或]|但(?:是)?|并(?=核对|确认|检查|要求|[无有])')
_TEXT = re.compile(
    r'中文|汉字|英文|英语|胸字|印字|字样|字幕|字母|标语|文字|字迹|错字|漏字|多字|拼写|乱码|'
    r'无字|无标签|写成|写错|误写|拼错|拼成|漏写|只写|须写|写着|改字|\b(?:text|lettering|letters|characters)\b',
    re.I)
# Consume a closed vocabulary of scope, locations and lettering deviations.
# Leaving even one unknown predicate unconsumed retains the entire clause.
_TEXT_TOKENS = re.compile(
    r'只|需|须|请|待|仅|确保|确认|实际|实图|核验|核对|检查|可见|必须|要|保证|修复|修正|更正|去掉|去除|重写|补齐|删除|'
    r'画面|背景|图中|全图|成图|门牌|招牌|标牌|站牌|牌面|屏幕|广告位|服装|衣服|上衣|胸前|胸口|胸牌|道具|包装|原|标签|上|正面|的|'
    r'应当|应|有|无|不要|不能|不得|不应|不含|不可|没有|禁止|出现|带有|存在|任何|多余|其他|使用|用|为|保留|全|允许|'
    r'内容|字符|语言|位置|是|否|有误|误|不符|不对|不匹配|错配|正确|错误|不清|错位|错|缺失|缺少|多出|写反|'
    r'清楚|清晰|可读|一致|准确|将|把|改|从|被|写|成|了|少|多|漏|个|一|两|三|字|文|'
    r'[\s“”‘’"「」《》：:。！!？?\x60_–\-A-Za-z0-9]+')
_ENGLISH_TEXT = re.compile(
    r'(?:no|without|unexpected|extra|missing|incorrect|misspelled)(?: (?:visible|chinese|english|readable|any|other))*'
    r' (?:text|lettering|letters|characters|words)', re.I)


def _lettering(clause):
    if clause.isascii():
        return bool(_ENGLISH_TEXT.fullmatch(clause))
    return bool(_TEXT.search(clause)) and not _TEXT_TOKENS.sub('', _TEXT.sub('', clause))


def visual_part(text):
    if not isinstance(text, str) or not text:
        return text
    if not _TEXT.search(text) and not _ENGLISH_TEXT.search(text):
        return text
    parts = [p.strip() for p in _SEPARATORS.split(text) if p.strip()]
    kept = [p for p in parts if not _lettering(p)]
    return '，'.join(kept) if len(kept) != len(parts) else text


def reminder(material):
    """Return just the physical requirement and actual uses, or None for text only."""
    note = material['note']
    body = visual_part(note.get('note', ''))
    requirement = visual_part(material.get('requirement', ''))
    if not body and not requirement:
        return None
    cards = []
    for item in material['cards']:
        # Text planning and instructions for generated pixels are not evidence
        # about an adopted image. Keep the card, image version and actual use.
        card = {k:v for k,v in item['card'].items() if k not in ('imagePrompt','imageText')}
        if 'description' in card:
            card['description'] = visual_part(card['description'])
        cards.append(dict(item, card=card))
    return dict(material, note=dict(note,note=body or requirement), requirement=requirement or body, cards=cards)


def physical_issues(issues):
    return [dict(issue,text=text) for issue in issues if (text := visual_part(issue['text']))]


def assessment(item):
    critical = physical_issues(item['critical'])
    minor = physical_issues(item['minor'])
    if item['critical'] and not critical:
        return dict(item, critical=[], minor=minor, verdict='usable', reason=RETAIN)
    return dict(item, critical=critical, minor=minor, reason=visual_part(item['reason']) or RETAIN)


def choice(decision):
    if decision.get('action') not in ('repair','reuse'):
        return decision
    reason = visual_part(decision['reason'])
    return dict(decision,reason=reason) if reason else dict(action='use',reason=RETAIN)


def reminder_verdict(decision):
    """Do not turn a spelling complaint into evidence about a physical requirement."""
    fields = {k:visual_part(decision[k]) for k in ('reason','observed','expected') if k in decision}
    if decision['action']=='repair' and fields.get('observed'):
        fields['reason'] = fields.get('reason') or fields['observed']
        return dict(decision, **fields)
    if decision['action']!='repair' and fields.get('reason'):
        return dict(decision, **fields)
    return dict(action='use_existing',reason=RETAIN,limitation='未取得本项非文字关系的明确观察',
                usage='按已采用的素材用途使用，不作为本项关系已核实的依据')
