"""Render frozen project parameters in a director-editable video template.

Only named fields are substituted, once. Project text, dialogue and model prose
are values, never executable expressions or a second layer of template source.
"""
from collections import Counter
import json
from pathlib import Path
import re

from .errors import Rejected

_LAYOUTS = json.loads((Path(__file__).resolve().parents[2] / "configs" / "video-output-templates.json").read_text())
_OLD_FIELDS = {
    "body": "references pair_rules character_changes visual_style story shots sound music",
    "reference": "label description",
    "shot": "marker time panel action",
    "identity": "scope character",
    "group": "actor states",
    "change": "ranges source change",
}
_FIELDS = {
    "body": "references pair_rules visual_style story shots sound music",
    "reference": "label description",
    "shot": "marker time panel action",
    "identity": "character",
    "frame": "label",
    "cue": "label",
}
_TOKEN = re.compile(r"\{\{([a-z_]+)\}\}")
_HEADERS = {
    "happywan": ("Reference media:", "Story and camera:", "Shots:", "Sound:", "Music:"),
    "h3": ("subject_definitions:", "summary:", "retention_analysis:", "detailed_description:",
           "overall_soundscape:", "non_diegetic_music:"),
}


def default(fmt):
    return dict(_LAYOUTS[fmt])


def project_style(db, pid):
    from .methodpack import load_config
    row = db.execute("SELECT config_id FROM project WHERE id=?", (pid,)).fetchone()
    return load_config(row[0]).get("videoStyle", {}) if row else {}


def translated(data, style):
    """Supply a project translation only for the matching legacy Chinese revision."""
    if not style.get("en"):
        return data
    doc = json.loads(data)
    blocks = doc.get("blocks") if isinstance(doc, dict) else None
    block = blocks.get("visual_style") if isinstance(blocks, dict) else None
    if not isinstance(block, dict) or block.get("en") or block.get("zh") != style.get("zh"):
        return data
    block["en"] = style["en"]
    return (json.dumps(doc, ensure_ascii=False, indent=2)+"\n").encode()


def inline(layout):
    return bool(layout and "frame" in layout)


def library_layout(layout, fmt):
    """Upgrade the library view, never a template already frozen at kickoff."""
    if not isinstance(layout, dict) or set(layout) != set(_OLD_FIELDS):
        return layout
    new = default(fmt)
    new.update({k: layout[k] for k in ("reference", "shot", "body")})
    new["body"] = "\n".join(row for row in new["body"].splitlines() if row.strip() != "{{character_changes}}")
    if layout["identity"] != "Identity{{scope}}. {{character}}":
        new["identity"] = layout["identity"]
    return new


def validate(layout, fmt):
    fields = _FIELDS if inline(layout) else _OLD_FIELDS
    if not isinstance(layout, dict) or set(layout) != set(fields) or fmt not in _HEADERS:
        raise Rejected("请按所选视频格式填写输出模板、角色行和承接图格式")
    clean = {}
    for key, names in fields.items():
        value = layout[key]
        if not isinstance(value, str):
            raise Rejected("输出模板须使用文字")
        value = value.replace("\r\n", "\n").strip()
        if fields is _FIELDS:
            optional = {"identity": "scope", "frame": "shots"}.get(key)
            if optional and optional in _TOKEN.findall(value):
                names += " " + optional
        missing = Counter(names.split()) - Counter(_TOKEN.findall(value))
        extra = Counter(_TOKEN.findall(value)) - Counter(names.split())
        if missing or extra or re.search(r"[{}]", _TOKEN.sub("", value)):
            raise Rejected("输出模板参数须各出现一次，请核对 " + "、".join([*missing, *extra] or ["双花括号"]))
        if key != "body" and "\n" in value:
            raise Rejected("素材、角色、承接和逐镜格式每项限一行")
        if re.search(r"[\u3400-\u9fff]|\[Shot \d+\]|\b(?:Image|Audio|Video) \d+\b|<(?:Subject|Picture|Video|Audio) \d+>", value):
            raise Rejected("输出模板用英文，角色、镜号与素材编号请使用参数")
        clean[key] = value
    if inline(clean) and not clean["frame"].startswith("{{label}}:"):
        raise Rejected("承接图行须以 {{label}}: 开头")
    if not clean["reference"].startswith("{{label}}:"):
        raise Rejected("素材行须以 {{label}}: 开头，以便识别实际附件")
    if not clean["shot"].startswith("{{marker}}{{time}} | {{panel}}"):
        raise Rejected("逐镜行须保留开头的镜号、时间和格位参数")
    body = clean["body"]
    headers = _HEADERS[fmt]
    found = list(re.finditer(r"(?m)^(?:" + "|".join(map(re.escape, headers)) + ")", body))
    if tuple(m[0] for m in found) != headers or not body.startswith(headers[0]+"\n"):
        raise Rejected("保留所选格式的栏目及顺序 " + " / ".join(headers))
    sections = [body[m.end():found[i+1].start() if i+1<len(found) else None].strip()
                for i,m in enumerate(found)]
    intro, story, *middle, shots, sound, music = sections
    if (not all(token in intro.splitlines() for token in ("{{references}}", "{{pair_rules}}"))
            or (not inline(clean) and ("{{character_changes}}" not in intro.splitlines()
                or intro.index("{{character_changes}}") < max(intro.index("{{references}}"), intro.index("{{pair_rules}}"))))
            or "{{story}}" not in story or "{{visual_style}}" not in intro+story
            or shots != "{{shots}}" or "{{sound}}" not in sound or music != "{{music}}" or not all(middle)):
        raise Rejected("参考和同框原文在开头。画风放在开头或故事栏，逐镜和音乐栏各保留对应参数，声音栏保留声音参数")
    return clean


def fill(pattern, values):
    return _TOKEN.sub(lambda match: values[match[1]], pattern)


def bind(contract, profile, blocks):
    """Only kickoffs with an output layout participate. Never upgrade a frozen old draft."""
    layout = profile.get("outputTemplate")
    if not layout:
        return contract
    style = ((blocks.get("visual_style") or {}).get("en") or "").strip()
    return dict(contract, outputTemplate=validate(layout, profile["format"]), visualStyle=style)


def compose(layout, values):
    # Rebinding regenerates the reference prefix but retains locally edited events.
    line = (_HEADERS["happywan" if layout["body"].startswith("Reference media:") else "h3"][1]
            if inline(layout) else "{{character_changes}}")
    before, after = layout["body"].split(line, 1)
    def expand(text):
        lines = (fill(row, values) for row in text.splitlines())
        return "\n".join(row for row in lines if row.strip())
    header = expand(before) + "\n"
    return header, header + expand(line + after)
