"""Fine-grained locations within a story or a single character card."""
import re

from .generationids import clauses


EARLY = {"story", "characters", "world", "treatment", "script"}
PARAGRAPH = re.compile(r"第\s*(\d+|[一二三四五六七八九十]+)\s*(?:自然)?段")
CHARACTER_FIELDS = {"name", "identity", "goal", "behavior", "obstacle", "voice",
                    "identityReason", "identityRequired"}


def paragraphs(text):
    """Keep original offsets, including spaces, blank lines and CRLF between paragraphs."""
    return {str(i): m for i, m in enumerate(
        (m for m in re.finditer(r"[^\r\n]+", text or "") if m[0].strip()), 1)}


def _number(value):
    if value.isdigit():
        return str(int(value))
    digits = " 一二三四五六七八九"
    if len(value) == 1 and value in digits:
        return str(digits.index(value))
    a, sep, b = value.partition("十")
    if sep and len(a) <= 1 and len(b) <= 1 and a in digits and b in digits:
        return str(10 * (digits.index(a) if a else 1) + digits.index(b))
    raise ValueError("请以原稿实际段号指定要改的梗概段落")


def _targets(parts, request, anchors):
    # An exact location supplied by the expert takes precedence over references in the reason.
    found, ambiguous = set(), []
    for anchor in anchors or ():
        if not isinstance(anchor, str) or not anchor.strip():
            continue
        loc = PARAGRAPH.match(anchor.strip())
        if loc:
            found.add(_number(loc[1]))
            continue
        quote = anchor.strip().strip('“”「」"')
        hits = [k for k, row in parts.items() if quote in row[0]]
        if len(hits) == 1:
            found.add(hits[0])
        elif len(hits) > 1:
            ambiguous.append(hits)
    if not found:
        for part, exclude in clauses(request):
            if exclude or re.search(r"保留|沿用|不变|不动", part):
                continue
            if re.search(r"改|修|调整|替换|补写|补充|删去", part):
                found.update(_number(i) for i in PARAGRAPH.findall(part))
    if not found <= parts.keys():
        raise ValueError("指定的梗概段落不在原稿中")
    if any(found.isdisjoint(hits) for hits in ambiguous):
        raise ValueError("同一句原文出现在多段，请在梗概中指定要改的实际段号")
    return [i for i in parts if i in found]


def refine(stage, doc, scope, request="", anchors=()):
    """Bind old field-level orders on intake as well as before dispatch. Never extend a scope."""
    if not isinstance(scope, dict):
        return scope
    if stage == "story" and "synopsis" in scope:
        parts = paragraphs(doc.get("synopsis"))
        if scope["synopsis"] is None and len(parts) > 1:
            targets = _targets(parts, request, anchors)
            if targets:
                return dict(scope, synopsis=dict(paragraphs=targets))
        elif isinstance(scope["synopsis"], dict):
            ids = scope["synopsis"].get("paragraphs")
            if not isinstance(ids, list) or not ids or any(not isinstance(i, str) or i not in parts for i in ids):
                raise ValueError("请点名原梗概中实际存在的段落")
            return dict(scope, synopsis=dict(paragraphs=[i for i in parts if i in ids]))
    if stage == "characters" and isinstance(scope.get("characters"), list) and len(scope["characters"]) == 1:
        # A named field on one card is unambiguous. Do not infer subfields from plot descriptions.
        for part, skip in clauses(request):
            if not skip and re.search(r"(?:仅|只)(?:需)?(?:修改|调整|修正|改|补)", part):
                keys = [k for k in sorted(CHARACTER_FIELDS) if re.search(
                    rf"(?<![a-zA-Z]){k}(?![a-zA-Z])", part)]
                if keys:
                    return dict(scope, characters={scope["characters"][0]: keys})
    return scope


def fragment(text, ids):
    parts = paragraphs(text)
    return "\n\n".join(parts[i][0] for i in ids)


def replace(text, ids, patch):
    old = paragraphs(text)
    if not isinstance(patch, str):
        raise ValueError("只提交点名的梗概段落文字")
    new = paragraphs(patch)
    if len(new) == len(old):
        if any(new[i][0] != m[0] for i, m in old.items() if i not in ids):
            raise ValueError("修改了未点名的梗概段落，请只修改第" + "、".join(ids) + "段")
        replacements = {i: new[i][0] for i in ids}
    elif len(new) == len(ids):
        replacements = {i: m[0] for i, m in zip(ids, new.values())}
    else:
        raise ValueError("请按原稿顺序逐一提交点名的梗概段落：" + "、".join(ids))
    for i in reversed(list(old)):
        if i in replacements:
            text = text[:old[i].start()] + replacements[i] + text[old[i].end():]
    return text


def check_character_fields(old, rows, keys):
    for r in old:
        code = str(r["id"])
        if code not in keys:
            continue
        patch = rows[code]
        if not set(keys[code]) <= patch.keys():
            raise ValueError("未提交点名的角色字段：" + code + " " + "、".join(keys[code]))
        if any(k not in keys[code] and r.get(k) != value for k, value in patch.items()):
            raise ValueError("不能改动未点名的角色字段：" + code + "，只改 " + "、".join(keys[code]))
