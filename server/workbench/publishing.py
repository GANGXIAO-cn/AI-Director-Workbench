"""Project-defined copy fields and deterministic platform assembly."""
import re

from .errors import Rejected

CORE = {"title": "发布标题", "body": "正文", "tags": "话题标签"}
YOUTUBE_LABEL = "YouTube 后台搜索标签"
MUSIC_FIELDS = (("suno_style", "Style of Music"), ("suno_exclude", "Exclude Styles"))
LEGACY_KEYS = dict(MUSIC_FIELDS)
DEFAULTS = dict(title_prefix="", title_max_chars=100, body_fixed_lines=[], fixed_tags=[],
                max_extra_tags=10, forbidden_chars=[], additional_fields=[])


def check_tiktok_copy(title, body, tags, topic_limit=None):
    """Check explicit off-platform addresses/CTAs; product truth is judged by the existing reviewers."""
    text = "\n".join([title, body, *tags])
    if re.search(r"https?://|www\.|\b(?:link in bio|puggyroom\.com|puggy\.room)\b", text, re.I):
        raise Rejected("TikTok Shop 文案不能包含站外链接或 link in bio 引导")
    if topic_limit is not None:
        if any(not re.fullmatch(r"\w+", t) for t in tags):
            raise Rejected("TikTok 每个话题须为一个完整词，不能夹带多个井号或说明文字")
        embedded = re.findall(r"(?<![\w/])#(\w+)", title + "\n" + body)
        if len(embedded) + len(tags) > topic_limit:
            raise Rejected(f"TikTok 本项目标题、正文和标签合计最多 {topic_limit} 个话题")



def unique_tags(tags):
    seen = set()
    result = []
    for value in tags:
        tag = value.strip().lstrip("#").strip()
        if not tag:
            raise Rejected("标签须有实际内容")
        if tag.casefold() not in seen:
            seen.add(tag.casefold())
            result.append(tag)
    return result


def tag_instruction(cfg):
    limit = cfg["max_extra_tags"]
    if cfg.get("tag_policy") == "platform_v1":
        return ("本集 tags 是按相关度排序的英文搜索词库，允许自然的多词短语，品牌固定词由系统添加。"
                "围绕本集实际事件、动作、场景、角色关系、道具和题材，尽量覆盖不同的观众搜索表达。"
                "相关词充分时，给足候选以尽量用满 YouTube 后台的 500 字符，含逗号及带空格短语的引号；"
                "可多给候选供程序按相关度装配。"
                "在 extraFields.public_topics 单独写适合本集 YouTube 简介的英文话题，按相关度排序，用逗号分隔；"
                "公开话题尽量覆盖有依据的不同主题，避免过度标记；超过 60 个会使 YouTube 忽略全部话题，不是要填满的目标。"
                "extraFields.facebook_topics 按 Facebook 选与画面直接相关且不堆砌的英文话题，逗号分隔，最相关的在前。Instagram 从中取最相关的最多 5 个。标题和正文不另加井号标签。"
                "不要借无关热搜、品牌、人物、促销或误导性说法扩量，也不要罗列同义变体；"
                "相关词已覆盖就结束，不为用满额度硬凑。")
    if limit == 0:
        return "发布设置的本集标签名额为零，tags 交空数组。"
    if cfg.get("platform") == "tiktok_shop":
        return (f"tags 按本集真实销售款、品类、可见用途和场景选择，相关项够时用满项目的 {limit} 个名额。"
                "只有确实参加的活动才用活动标签。不能借无关品牌、热搜、未证实功效或促销词引流。"
                "标题和正文不另塞话题；tags 每项写一个可发布的话题词，不带井号。")
    low = min(cfg.get("target_extra_tags", 8), limit)
    target = f"{low} 至 {limit}" if low < limit else str(limit)
    return (f"tags 只写本集新增标签，建议 {target} 个，最能代表本集的放在前面。按实际梗概和分段里的地点、关键道具、"
            "角色行动、冲突或结果选具体的英文搜索词。优先选观众看这一集会搜的词；同义词不凑数，"
            "不用固定标签、井号或每集通用的词串；配乐发布包使用小写英文字母和数字。")


def settings(raw):
    if raw is None:
        return DEFAULTS.copy()
    if not isinstance(raw, dict):
        raise Rejected("发布设置须为对象")
    cfg = dict(DEFAULTS, **raw)
    if cfg.get("platform") == "tiktok_shop":
        cfg.setdefault("tag_policy", "tiktok_shop_v1")
    if "additional_fields" not in raw:
        # Earlier profiles omitted the field list.
        cfg["additional_fields"] = [dict(key=k, label=v, required=k!="suno_exclude") for k,v in MUSIC_FIELDS]
    for key in ("max_extra_tags", "title_max_chars"):
        if type(cfg[key]) != int or cfg[key] < (1 if key=="title_max_chars" else 0):
            raise Rejected("标题和标签数量上限须为有效整数")
    if "target_extra_tags" in cfg and (type(cfg["target_extra_tags"]) != int or cfg["target_extra_tags"] < 0):
        raise Rejected("本集标签目标数量须为非负整数")
    for key in ("body_fixed_lines","fixed_tags","forbidden_chars"):
        if not isinstance(cfg[key],list) or not all(isinstance(v,str) and v.strip() for v in cfg[key]):
            raise Rejected("固定行、标签和禁用字符须为文本列表")
    if not isinstance(cfg["title_prefix"],str) or not isinstance(cfg.get("hook_emoji",""),str):
        raise Rejected("标题前缀与结尾标记须为文本")
    if not isinstance(cfg["additional_fields"],list):
        raise Rejected("扩展发布字段须为列表")
    cfg["additional_fields"] = [f for f in cfg["additional_fields"] if not isinstance(f, dict) or f.get("key") != "suno_title"]
    cfg["fixed_tags"] = unique_tags(cfg["fixed_tags"])
    if cfg.get("tag_policy") == "platform_v1":
        keys = {f["key"] for f in cfg["additional_fields"] if isinstance(f, dict) and isinstance(f.get("key"), str)}
        for key, label in (("public_topics", "YouTube 简介话题候选"), ("facebook_topics", "Facebook 话题候选")):
            if key not in keys:
                cfg["additional_fields"].append(dict(key=key, label=label, required=False))
    if cfg.get("copy_format") not in (None, "instrumental_v1"):
        raise Rejected("未知发布包格式")
    if cfg.get("copy_format") == "instrumental_v1" and not cfg.get("hook_emoji"):
        raise Rejected("配乐发布包须配置正文结尾表情")
    seen = set(CORE) | {"music","cues","extraFields","__proto__","constructor","prototype"}
    if cfg.get("tag_policy") == "platform_v1":
        seen.add("instagram_topics")
    for field in cfg["additional_fields"]:
        if not isinstance(field,dict):
            raise Rejected("发布字段须为对象")
        key=field.get("key")
        if not isinstance(key,str) or not re.fullmatch("[a-z][a-z0-9_]{0,50}",key) or key in seen:
            raise Rejected("发布字段编号须为唯一的小写英文标识")
        if not isinstance(field.get("label"),str) or not field["label"].strip() or type(field.get("required", False)) != bool:
            raise Rejected("发布字段须有名称及有效的必填标记")
        seen.add(key)
    if cfg.get("copy_format") == "instrumental_v1" and not LEGACY_KEYS.keys() <= seen:
        raise Rejected("配乐发布包须保留风格与排除风格两个音乐字段")
    return cfg


def instrumental_draft_schema(cfg):
    def record(properties):
        return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)

    string = {"type": "string"}
    fields = dict(title=string, body=string, tags=dict(type="array", items=string),
                  tempoBpm=dict(type="integer", minimum=10, maximum=999),
                  music=dict(type="string", enum=["enabled", "backup"]),
                  cues=dict(type="array", items=record(dict(segment=string, at=string, action=string))))
    if "target_extra_tags" in cfg and cfg.get("tag_policy") != "platform_v1":
        fields["tags"].update(minItems=min(cfg["target_extra_tags"], cfg["max_extra_tags"]), maxItems=cfg["max_extra_tags"])
    custom = {}
    for item in cfg["additional_fields"]:
        (fields if item["key"] in LEGACY_KEYS else custom)[item["key"]] = string
    if custom:
        fields["extraFields"] = record(custom)
    return record(fields)


def instrumental_draft_fields(reply, schema, cfg):
    from jsonschema import Draft202012Validator
    problem = next(Draft202012Validator(schema).iter_errors(reply), None)
    if problem:
        raise ValueError("发布稿 " + ".".join(map(str, problem.absolute_path)) + " " + problem.message)
    fields = dict(reply)
    fixed = {tag.casefold() for tag in cfg.get("fixed_tags", [])}
    fields["tags"] = [tag.lower() for tag in unique_tags(fields["tags"]) if tag.casefold() not in fixed]
    required_tags = schema["properties"]["tags"].get("minItems", 0)
    if len(fields["tags"]) < required_tags:
        raise ValueError(f"去除固定标签和重复词后，本集还须补足 {required_tags} 个不同的剧情标签")
    tempo = fields.pop("tempoBpm")
    style = re.sub(r"\b\d{2,3}\s*BPM\b", "", fields["suno_style"], flags=re.I).strip(" ,，")
    fields["suno_style"] = f"{tempo} BPM, {style}" if style else f"{tempo} BPM"
    # This is the independent post-production score, not music baked into H3 clips.
    fields.setdefault("music", "enabled")
    return fields


def youtube_keywords(tags):
    """The YouTube Data API counts separators and quotes around multiword tags."""
    selected = []
    used = 0
    for tag in unique_tags([" ".join(t.split()) for t in tags]):
        if "," in tag or "，" in tag or "#" in tag:
            raise Rejected("后台搜索标签每项填写一个词或短语，项内不写逗号或井号")
        cost = len(tag) + (2 if " " in tag else 0) + bool(selected)
        if used + cost <= 500:
            selected.append(tag)
            used += cost
    return selected


def public_topics(text, candidates, fixed, title, body, limit):
    # Writers choose public topics separately. Manual or earlier drafts can reuse ranked candidates.
    words = [t.strip() for t in re.split(r"[,，\n]", text) if t.strip()]
    if not words:
        words = [t for t in candidates if re.fullmatch(r"[a-zA-Z0-9_]+", t)]
    topics = unique_tags(["".join(word.split()).lower() for word in [*words, *fixed]])
    if any(not re.fullmatch(r"[a-z0-9_]+", t) for t in topics):
        raise Rejected("公开话题请用逗号分隔，每个话题只含英文字母、数字或下划线")
    embedded = re.findall(r"(?<![\w/])#(\w+)", title + "\n" + body)
    if len(embedded) > limit:
        raise Rejected(f"标题与正文中已有的话题超过 {limit} 个，请在话题字段统一填写")
    seen = {tag.casefold() for tag in embedded}
    return [tag for tag in topics if tag.casefold() not in seen][:limit-len(embedded)]


def field_values(content, cfg):
    extra = content.get("extraFields") or {}
    if not isinstance(extra,dict):
        raise Rejected("扩展发布字段须为对象")
    values = {}
    for field in cfg["additional_fields"]:
        key = field["key"]
        value = content.get(key, "") if key in LEGACY_KEYS or key == "suno_title" else extra.get(key, "")
        if not isinstance(value,str) or (field.get("required") and not value.strip()):
            raise Rejected(field["label"]+"须有实际文本")
        values[key]=value
    return values


COPY_HEADINGS = {"title": "标题", "body": "正文", "tags": "话题标签", "suno_title": "Title",
                 "suno_style": "Style of Music", "suno_exclude": "Exclude Styles"}


def read_copy_blocks(markdown):
    """Read the labelled, independently copyable text blocks of a published pack."""
    fields = {}
    heading = None
    block = None
    for line in markdown.splitlines():
        if block is not None:
            if line.strip() == "```":
                if heading in fields:
                    raise Rejected(f"同一标题下有多个代码块：{heading}")
                fields[heading] = "\n".join(block)
                block = None
            else:
                block.append(line)
        elif line.startswith("#"):
            heading = line.lstrip("#").strip()
        elif heading is not None and line.strip() == "```text":
            block = []
    if block is not None:
        raise Rejected(f"代码块未闭合：{heading}")
    return fields


def check_copy_pack(markdown, cfg):
    blocks = read_copy_blocks(markdown)
    headings = dict(COPY_HEADINGS)
    platform_pack = cfg.get("tag_policy") == "platform_v1" and YOUTUBE_LABEL in blocks
    if platform_pack:
        headings["tags"] = YOUTUBE_LABEL
    for heading in (headings[key] for key in (*CORE, *LEGACY_KEYS)):
        if not blocks.get(heading, "").strip():
            raise Rejected(f"缺少或为空：{heading}")
    title, body, raw_tags = (blocks[headings[key]] for key in CORE)
    for key in CORE:
        if any(ch in blocks[headings[key]] for ch in cfg["forbidden_chars"]):
            raise Rejected(f"{COPY_HEADINGS[key]}含禁用字符")
    if "\n" in title or not title.startswith(cfg["title_prefix"]) or len(title) > cfg["title_max_chars"]:
        raise Rejected("发布标题须单行，符合项目标题前缀和长度")
    lines = body.split("\n")
    if lines[1:] != cfg["body_fixed_lines"]:
        raise Rejected("正文的行数或固定行与发布设置不符")
    marker = " " + cfg["hook_emoji"]
    if not lines[0].endswith(marker) or len(lines[0].strip()) <= len(marker):
        raise Rejected("正文第一行须有剧情并以空格和项目表情结尾")
    if title.casefold() in body.casefold():
        raise Rejected("正文重复了标题")
    if "link in bio" in body.casefold():
        raise Rejected("正文不能写 link in bio")
    tags = raw_tags.split(", ")
    fixed = cfg["fixed_tags"]
    if "#" in raw_tags or tags[:len(fixed)] != fixed:
        raise Rejected("话题标签须以固定标签开头，原始字段不加 #")
    extra = tags[len(fixed):]
    if platform_pack:
        if tags != youtube_keywords(tags):
            raise Rejected("YouTube 后台标签须去重并符合 500 字符上限")
    elif len(extra) > cfg["max_extra_tags"] or len(tags) != len({tag.casefold() for tag in tags}) or any(not re.fullmatch("[a-z0-9]+", t) for t in extra):
        raise Rejected("本集标签须符合数量、小写字母数字、去重和逗号加空格规则")
    if platform_pack:
        for heading, limit in (("YouTube 简介话题", 60), ("Facebook 公开话题", cfg["max_extra_tags"]), ("Instagram 公开话题", 5)):
            if heading not in blocks:
                raise Rejected("缺少平台话题字段：" + heading)
            raw = blocks[heading].split()
            formatted = public_topics(", ".join(raw), [], [], title, body, limit)
            if raw != ["#" + t for t in formatted]:
                raise Rejected(f"{heading}须去重并符合实际可用话题名额")
    if "vocals" not in blocks["Exclude Styles"].lower():
        raise Rejected("Exclude Styles 须排除 vocals")
    if not re.search(r"\b\d{2,3}\s*BPM\b", blocks["Style of Music"], re.I):
        raise Rejected("Style of Music 须写 BPM")
    if "Instrumental" not in markdown:
        raise Rejected("须注明 Instrumental")
    ig_topics = blocks["Instagram 公开话题"] if platform_pack else " ".join("#" + t for t in tags)
    return dict(title=title, tags=tags, instagram_caption="\n\n".join(filter(None, [title, body, ig_topics])))


def pack_markdown(fields, labels, cfg):
    strict = cfg.get("copy_format") == "instrumental_v1"
    headings = {**labels, **COPY_HEADINGS} if strict else labels
    if cfg.get("tag_policy") == "platform_v1":
        headings = {**headings, "tags": YOUTUBE_LABEL}
    lines = []
    for key, value in fields.items():
        if strict and (any(line.strip() == "```" for line in value.splitlines()) or "\n" in headings[key]):
            raise Rejected("发布字段包含会打断复制块的换行标题或围栏")
        lines.append("## " + headings[key] + "\n" + ("```text\n" + value + "\n```" if strict else value))
    if strict:
        lines.append("Instrumental：开；Lyrics：留空。")
    return "\n\n".join(lines)


def cue_time_ms(value):
    clock = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):([0-5]\d)(?:[.．](\d{1,3}))?", value)
    if clock:
        h, m, sec, fraction = clock.groups()
        if h and int(m) >= 60:
            return None
        return ((int(h or 0)*60 + int(m))*60 + int(sec))*1000 + int((fraction or "").ljust(3,"0"))
    seconds = re.fullmatch(r"(\d+)(?:[.．](\d{1,3}))?\s*(?:s|秒)?", value, re.I)
    if seconds:
        return int(seconds[1])*1000 + int((seconds[2] or "").ljust(3,"0"))
    return None


def check_cue_time(cue, segment):
    values = [cue_time_ms(v.strip()) for v in re.split(r"[–—~～至到-]", cue["at"].strip())]
    if len(values) not in (1,2) or None in values:
        raise Rejected(f"{segment['segment']} 的对位请填写全片时间点或起止时间，例如 {segment['at']}")
    start, end = [cue_time_ms(v) for v in segment["at"].split("–")]
    if values[0] < start or values[-1] > end or (len(values)==2 and values[0] >= values[1]):
        raise Rejected(f"{segment['segment']} 的对位须落在全片设计时窗 {segment['at']} 内")


def cue_rows(cues, music, segments, strict, frozen=True):
    if music not in ("backup", "enabled"):
        raise Rejected("音乐使用状态须为启用或备用")
    if not isinstance(cues, list) or any(not isinstance(c, dict) or
            any(not isinstance(c.get(k), str) or not c[k].strip() for k in ("at", "action")) for c in cues):
        raise Rejected("音乐对位须逐项填写全片设计时间和音乐处理")
    if not frozen:
        return cues  # Older editions retain their authored rows; their original time budget was not recorded.
    known = {s["segment"]:s for s in segments}
    covered = set()
    for c in cues:
        sid = c.get("segment")
        if sid and (not isinstance(sid, str) or sid not in known):
            raise Rejected(f"音乐对位的段号 {sid} 不在本版制作依据中")
        if sid:
            check_cue_time(c, known[sid])
            covered.add(sid)
    if music == "enabled":
        if strict and known.keys() - covered:
            raise Rejected("启用配乐时须补齐分段对位："+"、".join(sorted(known.keys()-covered)))
        return cues
    # Preserve the author's optional cue instructions separately from the active no-music timeline.
    rows = [dict(segment=s["segment"], at=s["at"], action="不放背景音乐") for s in segments]
    for c in cues:
        if c.get("action") != "不放背景音乐" or not any(c == r for r in rows):
            rows.append(dict(c, action="备用对位（未启用） · "+c["action"]))
    return rows
