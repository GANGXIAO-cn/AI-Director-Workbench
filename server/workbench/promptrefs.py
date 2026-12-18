"""Edit the ordered inputs and the tag references in the same prompt version."""
import re

from . import readable, stages, videoformats
from .errors import Rejected


def edited_entry(entry, draft):
    if draft is None:
        return dict(entry)
    if (not isinstance(draft, dict) or not isinstance(draft.get("txt"), str)
            or any(not isinstance(draft.get(k), list) or any(not isinstance(v, str) for v in draft[k])
                   for k in ("ambience", "dialogue"))):
        raise Rejected("本段编辑须包含提示词正文、环境声和对白列表")
    sound = dict(entry.get("sound") or {}, ambience=draft["ambience"], dialogue=draft["dialogue"])
    updated = dict(entry, txt=draft["txt"], sound=sound)
    from .roleassembly import check
    try:
        check(updated,entry)
    except ValueError as exc:
        raise Rejected(str(exc)) from exc
    return updated


def renumber(refs, text):
    mapping = {}
    for ref, label in zip(refs, stages.expected_labels(refs)):
        mapping[ref["label"]] = label
        ref["label"] = label
    if text.startswith(videoformats.HAPPY_HEADER):
        from .officialh3 import QUOTED_LITERAL
        lookup = {videoformats.native_label(old): videoformats.native_label(new) for old,new in mapping.items()}
        protected = re.compile(QUOTED_LITERAL.pattern + "|" + videoformats.MEDIA.pattern)
        text = protected.sub(lambda m:lookup.get(m[0],m[0]), text)
        definitions = videoformats.split_sections(text)[0]
        indexed = {m[0]:line for line in definitions.splitlines()
                   if (m:=videoformats.MEDIA.match(line.strip()))}
        if set(indexed) == set(lookup.values()) and len(indexed) == len(definitions.splitlines()):
            text = text.replace(definitions, "\n".join(indexed[label] for label in lookup.values()),1)
        return text, mapping
    from .officialh3 import MEDIA, native_label
    native = {native_label(old):native_label(new) for old,new in mapping.items()}
    text = MEDIA.sub(lambda match: native.get(match[0], match[0]), text)
    return stages.LABEL_RE.sub(lambda m: mapping.get(m[0], m[0]), text), mapping


def add_definition(entry, label, purpose):
    text = entry["txt"]
    if entry.get("prompt_format") == "happywan":
        from .officialh3 import has_unquoted_chinese
        if has_unquoted_chinese(purpose):
            raise Rejected("请用英文说明这份参考的用途，原语言对白和画面文字保留引号")
        definitions = videoformats.split_sections(text)[0]
        return text.replace(definitions, definitions+"\n"+videoformats.native_label(label)+": "+purpose, 1)
    if entry.get("prompt_format") == "h3_official":
        from .officialh3 import native_label
        return text.replace("subject_definitions:", "subject_definitions:\n" + native_label(label) + " " + purpose, 1)
    definition = f"{label}：{purpose}"
    if re.search(r"(?m)^[ \t]*" + re.escape(label) + r"[ \t]*[:：]", text):
        raise Rejected(f"正文已有 {label} 的定义，请先核对并移去重复定义")
    newline = "\r\n" if "\r\n" in text else "\n"
    if entry.get("prompt_format") != "readable_v3":
        return text + ("" if text.endswith("\n") else newline) + definition
    first, next_heading = readable.FLEX[:2]
    if text.count(first) != 1 or text.count(next_heading) != 1 or text.index(first) > text.index(next_heading):
        raise Rejected("请先补齐提示词的【参考素材】和【基本设定】栏")
    offset = text.index(next_heading)
    prefix = text[:offset]
    return prefix + ("" if prefix.endswith("\n") else newline) + definition + newline + text[offset:]


def without_reference(entry, ref, refs):
    label = ref["label"]
    # Only the generated definition may be dropped automatically. Keep every other user sentence.
    definition = re.compile(r"(?m)^" + re.escape(f"{label}：{ref.get('role', '')}") + r"\r?(?:\n|$)")
    text = entry["txt"]
    if entry.get("prompt_format") == "happywan":
        native = videoformats.native_label(label)
        line = re.escape(native + ": " + ref.get("role",""))
        text = re.sub(r"(?m)^" + line + r"\r?(?:\n|$)", "", text, count=1)
        if native in videoformats.media_labels(text):
            raise Rejected(f"正文仍在使用 {native}，请先改写相关用途及镜头")
        return renumber(refs, text)[0]
    if entry.get("prompt_format") == "readable_v3":
        body = readable.regions(text, "flex").get(readable.FLEX[0], "")
        if body:
            start = text.index(readable.FLEX[0]) + len(readable.FLEX[0])
            text = text[:start] + definition.sub("", body, count=1) + text[start+len(body):]
    else:
        text = definition.sub("", text, count=1)
    from .officialh3 import native_label
    if label in stages.LABEL_RE.findall(text) or native_label(label) in text:
        raise Rejected(f"正文仍在使用 {label}，请先改写引用该标签的文字，再移出本段")
    return renumber(refs, text)[0]
