"""Project-defined copy fields and deterministic platform assembly."""
import re

from .errors import Rejected

CORE = {"title": "发布标题", "body": "正文", "tags": "话题标签"}
YOUTUBE_LABEL = "YouTube 后台搜索标签"
UNIFIED_PLATFORMS = ("tiktok", "facebook", "instagram", "youtube")
PLATFORM_LABELS = {
    "tiktok": "TikTok",
    "facebook": "Facebook",
    "instagram": "Instagram",
    "youtube": "YouTube",
}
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


DRAFT_REPAIR_INSTRUCTION = (
    "沿用上轮标题、正文、标签和可用的配乐说明。把原回复中已有的内容归入对应字段；"
    "只按本集发布依据补齐缺项或改正报错处。配乐速度由写稿人确定，tempoBpm 必须写为整数。"
    "最终只交完整 JSON，不加标题行、代码围栏或填写说明。"
)


def score_style(tempo, text):
    """Keep prose intact when moving a standalone tempo to the delivery prefix."""
    style = re.sub(r"(?i)(?:\bat\s+)?\b\d{2,3}\s*BPM\b", "", text)
    style = re.sub(r"[ \t]+([,，;；.])", r"\1", style).strip(" ,，;；")
    return f"{tempo} BPM, {style}" if style else f"{tempo} BPM"


def instrumental_draft_fields(reply, schema, cfg):
    from jsonschema import Draft202012Validator
    errors = []
    for problem in Draft202012Validator(schema).iter_errors(reply):
        path = ".".join(map(str, problem.absolute_path))
        errors.append(f"{path} {problem.message}".strip())
    if errors:
        raise ValueError("发布稿：" + "；".join(errors))
    fields = dict(reply)
    fixed = {tag.casefold() for tag in cfg.get("fixed_tags", [])}
    fields["tags"] = [tag.lower() for tag in unique_tags(fields["tags"]) if tag.casefold() not in fixed]
    required_tags = schema["properties"]["tags"].get("minItems", 0)
    if len(fields["tags"]) < required_tags:
        raise ValueError(f"去除固定标签和重复词后，本集还须补足 {required_tags} 个不同的剧情标签")
    tempo = fields.pop("tempoBpm")
    fields["suno_style"] = score_style(tempo, fields["suno_style"])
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


def _clean_description(body: str) -> str:
    """Keep pure video description without trailing or inline hashtag dump."""
    lines = [ln.rstrip() for ln in (body or "").splitlines()]
    while lines and re.fullmatch(r"(?:#\w+\s*)+", lines[-1].strip()):
        lines.pop()
    cleaned = [re.sub(r"(?:\s+#[A-Za-z0-9_\u4e00-\u9fff]+)+\s*$", "", ln).rstrip() for ln in lines]
    return "\n".join(cleaned).strip()


def _format_hashtags(words, limit=None):
    cleaned = []
    seen = set()
    for raw in words:
        w = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff]+", "", str(raw or "").strip().lstrip("#"))
        if not w or w.casefold() in seen:
            continue
        seen.add(w.casefold())
        cleaned.append("#" + w)
        if limit and len(cleaned) >= limit:
            break
    return " ".join(cleaned)


def _split_candidates(text):
    if not text:
        return []
    if isinstance(text, list):
        return [str(x).strip() for x in text if str(x).strip()]
    return [t.strip() for t in re.split(r"[,，\n\s]+", str(text)) if t.strip()]


def sanitize_youtube_text(text):
    """YouTube Data API forbids '<' and '>' in title and description."""
    return re.sub(r"[<>]", "", str(text or "")).strip()


def youtube_tags_official_len(tags_list):
    """Compute YouTube API official tags character length (tags with spaces count +2 quotes, separated by commas)."""
    if not tags_list:
        return 0
    total = 0
    for idx, t in enumerate(tags_list):
        if idx > 0:
            total += 1  # comma
        total += len(t) + (2 if " " in t else 0)
    return total


def trim_youtube_tags(raw_tags, limit=500):
    """Deduplicate and strictly cap YouTube backend Tags to <= 500 chars by official YouTube API formula."""
    if isinstance(raw_tags, str):
        items = [x.strip().strip('"').strip("'") for x in re.split(r"[,，\n]+", raw_tags) if x.strip()]
    else:
        items = [str(x).strip().strip('"').strip("'") for x in (raw_tags or []) if str(x).strip()]
    seen = set()
    kept = []
    for item in items:
        clean = sanitize_youtube_text(item).lstrip("#").strip()
        if not clean:
            continue
        k = clean.lower()
        if k in seen:
            continue
        cand = [*kept, clean]
        if youtube_tags_official_len(cand) > limit:
            continue
        seen.add(k)
        kept.append(clean)
    return ", ".join(kept)


def format_plain_topics(raw_topics, *, max_count=5):
    """Format bare space-separated topic words WITHOUT '#' (SocialPublisher auto-prepends '#' for Facebook & Instagram)."""
    if isinstance(raw_topics, str):
        tokens = [t.strip().lstrip("#") for t in re.split(r"[\s,，;；\n]+", raw_topics) if t.strip().lstrip("#")]
    else:
        tokens = [str(t).strip().lstrip("#") for t in (raw_topics or []) if str(t).strip().lstrip("#")]
    seen = set()
    out = []
    for tok in tokens:
        clean = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff]+", "", tok)
        if not clean or clean.lower() in seen:
            continue
        seen.add(clean.lower())
        out.append(clean)
        if len(out) >= max_count:
            break
    return " ".join(out)


def format_chapters_block(chapters):
    """Format YouTube 16:9 long-video chapter timestamps (e.g. '00:00 Opening')."""
    lines = []
    for ch in (chapters or []):
        ts = str(ch.get("at") or "").strip()
        lbl = sanitize_youtube_text(ch.get("label") or ch.get("title") or "")
        if ts and lbl:
            lines.append(f"{ts} {lbl}")
    if not lines:
        return ""
    return "Chapters:\n" + "\n".join(lines)


def chapters_from_basis(basis):
    """Build default YouTube chapter timestamps from publish_basis segments."""
    segments = (basis or {}).get("segments") or []
    if not segments:
        return []
    chapters = []
    step = max(1, len(segments) // 6)
    for idx, seg in enumerate(segments):
        if idx == 0 or idx % step == 0 or idx == len(segments) - 1:
            raw_at = str(seg.get("at") or "00:00").split("–")[0].split("-")[0].strip()
            ms = cue_time_ms(raw_at)
            if ms is None:
                ts = "00:00"
            else:
                sec = max(0, int(round(ms / 1000.0)))
                ts = f"{sec // 60:02d}:{sec % 60:02d}"
            actions = seg.get("actions") or []
            first_action = ""
            if actions and isinstance(actions[0], dict):
                first_action = str(actions[0].get("action") or "").strip()
            label = first_action.split(".")[0].split("。")[0][:42].strip() or str(seg.get("segment") or f"Part {idx + 1}")
            chapters.append({"at": ts, "label": label})
    if chapters:
        chapters[0]["at"] = "00:00"
    return chapters


_CHAPTER_LINE = re.compile(r"^\s*(?:[-•*]\s*)?\[?((?:\d+:)?\d{1,3}:\d{2})\]?(?:\s+|[-–—]\s*)(.*)$")
_END_TOPICS = re.compile(r"(?:^|\s)((?:#[\w]+\s*)+)$")


def youtube_description(raw, aspect_ratio, chapters, segments=None):
    """Check authored offsets against the issued clock, not the length of a later cut."""
    text = sanitize_youtube_text(raw)
    if not text:
        raise Rejected("YouTube 描述不能为空")
    if str(aspect_ratio).strip() == "16:9":
        lines = [m for line in text.splitlines() if (m := _CHAPTER_LINE.fullmatch(line))]
        if lines and segments:
            end = cue_time_ms(segments[-1]["at"].split("–")[-1])
            previous = -1
            for index, line in enumerate(lines):
                at = cue_time_ms(line[1])
                if (at is None or not line[2].strip() or (not index and at != 0)
                        or at <= previous or (end is not None and at >= end)):
                    raise Rejected("YouTube 章节须从 00:00 开始，按本集时间递增并写明章节名，不能超出片长")
                previous = at
        if not lines and chapters:
            block = format_chapters_block(chapters)
            if block:
                tail = _END_TOPICS.search(text)
                body = text[:tail.start()].rstrip() if tail else text
                text = body + "\n\n" + block + ("\n\n" + tail[1] if tail else "")
    if len(text.encode("utf-8")) > 5000:
        raise Rejected("YouTube 描述含章节与话题须在 5000 字节以内，请精简正文并保留章节和话题")
    return text


def four_platform_schema():
    """Shared SocialPublisher-aligned 4-platform JSON schema (used by both Normal and Remake modes)."""
    return {
        "type": "object",
        "properties": {
            "youtube": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "tags": {"type": "string"},
                },
                "required": ["title", "description", "tags"],
                "additionalProperties": False,
            },
            "facebook": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "topics": {"type": "string"},
                },
                "required": ["title", "description", "topics"],
                "additionalProperties": False,
            },
            "instagram": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "topics": {"type": "string"},
                },
                "required": ["description", "topics"],
                "additionalProperties": False,
            },
            "tiktok": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "hashtags": {"type": "string"},
                    "tags": {"type": "string"},
                },
                "required": ["title", "description", "hashtags", "tags"],
                "additionalProperties": False,
            },
        },
        "required": ["youtube", "facebook", "instagram", "tiktok"],
        "additionalProperties": False,
    }


def four_platform_prompt_rules(*, aspect_ratio="9:16", website=None, is_tiktok_shop=False):
    """Shared SocialPublisher-aligned 4-platform writing rules for both Normal and Remake modes."""
    is_long_16_9 = str(aspect_ratio or "").strip() == "16:9"
    yt_ts_rule = (
        "   - **MANDATORY 16:9 LONG-VIDEO TIMESTAMPS**: Because this video is 16:9 widescreen (long-form), "
        "the YouTube `description` MUST include a clean YouTube Chapters section starting at `00:00` with 4–7 accurate `MM:SS Short Chapter Title` lines matching the real timeline, followed by 3–5 `#Hashtags` at the very bottom!\n"
        if is_long_16_9 else
        "   - Because this video is NOT 16:9 (short-form vertical/square), do NOT add chapter timestamps; end the YouTube `description` directly with 3–5 `#Hashtags`.\n"
    )
    if is_tiktok_shop:
        cta_rule = "NO external website URLs and NO 'link in bio' CTAs anywhere in any platform copy."
    elif website:
        cta_rule = f"Include a natural website CTA ({website}) in every description."
    else:
        cta_rule = "Keep descriptions engaging and tailored to this episode."
    return (
        "STRICT 4-PLATFORM RULES (SocialPublisher API-enforced):\n"
        f"{cta_rule}\n"
        "1. **YouTube**:\n"
        "   - `title`: Required, <= 100 characters, NO `<` or `>` characters.\n"
        "   - `description`: <= 5000 UTF-8 bytes, NO `<` or `>`, engaging 3–5 sentence story summary + CTA + 3–5 `#Hashtags` directly at the end of `description`.\n"
        f"{yt_ts_rule}"
        "   - `tags`: Comma-separated backend SEO tags (<= 480 chars total, pure keywords without `#`, tailored to this story).\n"
        "2. **Facebook**:\n"
        "   - `title`: <= 255 characters (for regular video; Reels ignores title).\n"
        "   - `description`: Pure engaging 2–4 sentence story copy + CTA (NO `#` hashtags inside description — SocialPublisher appends them automatically).\n"
        "   - `topics`: 3 to 5 BARE topic words separated by spaces WITHOUT `#` (e.g. `NightShift StoreClerk ClosingTime`).\n"
        "3. **Instagram**:\n"
        "   - NO title field.\n"
        "   - `description` (Caption): Concise 2–3 sentence aesthetic caption with line breaks + CTA (NO `#` inside caption; total with appended topics <= 2200 chars).\n"
        "   - `topics`: STRICTLY 3 to 5 BARE topic words separated by spaces WITHOUT `#` (IG recommends <= 5 topics to avoid reach throttling).\n"
        "4. **TikTok** (manual publishing):\n"
        "   - `title`: <= 100 chars punchy hook.\n"
        "   - `description`: Snappy 2-sentence caption with engagement question + CTA.\n"
        "   - `hashtags`: 3 to 5 `#Hashtags` separated by spaces.\n"
        "   - `tags`: 8 to 12 comma-separated keywords.\n"
        "Write pure English publishing copy tailored to this episode's actual story. No unrelated trending buzzwords or duplicate synonyms."
    )


def normalize_four_platform_copy(raw_platforms, *, aspect_ratio="9:16", chapters=None, cfg=None, fallback_title="", segments=None):
    """Validate and normalize 4-platform copy to SocialPublisher hard limits (shared by Normal & Remake)."""
    if not isinstance(raw_platforms, dict):
        raise Rejected("四平台发布文案须为对象")
    cfg = cfg or {}
    yt_raw = raw_platforms.get("youtube") or {}
    fb_raw = raw_platforms.get("facebook") or {}
    ig_raw = raw_platforms.get("instagram") or {}
    tt_raw = raw_platforms.get("tiktok") or {}
    for pk, raw in (("youtube", yt_raw), ("facebook", fb_raw), ("instagram", ig_raw), ("tiktok", tt_raw)):
        if not isinstance(raw, dict) or not str(raw.get("description") or "").strip():
            raise Rejected(f"{PLATFORM_LABELS.get(pk, pk)} 描述不能为空")

    yt_title = sanitize_youtube_text(yt_raw.get("title") or fallback_title)[:100]
    if not yt_title:
        raise Rejected("YouTube 标题不能为空")
    yt_desc = youtube_description(yt_raw.get("description"), aspect_ratio, chapters, segments)
    yt_tags = trim_youtube_tags(yt_raw.get("tags") or "", limit=500)

    fb_title = str(fb_raw.get("title") or fallback_title or yt_title).strip()[:255]
    fb_desc = _clean_description(str(fb_raw.get("description") or "").strip())[:63000]
    fb_topics = format_plain_topics(fb_raw.get("topics") or fb_raw.get("hashtags") or "", max_count=5)

    ig_topics = format_plain_topics(ig_raw.get("topics") or ig_raw.get("hashtags") or "", max_count=5)
    ig_budget = max(200, 2200 - len(ig_topics) - 20)
    ig_desc = _clean_description(str(ig_raw.get("description") or "").strip())[:ig_budget].rstrip()
    if len(re.findall(r"(?<![\w@])@[\w.]+", ig_desc)) > 20:
        raise Rejected("Instagram 文案最多提及 20 个账号")

    tt_title = str(tt_raw.get("title") or fallback_title or yt_title).strip()[:100]
    tt_desc = str(tt_raw.get("description") or "").strip()
    tt_hashtags_raw = tt_raw.get("hashtags") or tt_raw.get("topics") or ""
    tt_hashtags = _format_hashtags(_split_candidates(tt_hashtags_raw), limit=5)
    raw_tt_tags = [x.strip().lstrip("#") for x in re.split(r"[,，\n]+", str(tt_raw.get("tags") or "")) if x.strip().lstrip("#")]
    tt_tags = ", ".join(unique_tags(raw_tt_tags)[:12]) if raw_tt_tags else ""

    platforms = {
        "youtube": {
            "platform": "YouTube",
            "title": yt_title,
            "description": yt_desc,
            "hashtags": "",
            "tags": yt_tags,
        },
        "facebook": {
            "platform": "Facebook",
            "title": fb_title,
            "description": fb_desc,
            "hashtags": fb_topics,
            "tags": "",
        },
        "instagram": {
            "platform": "Instagram",
            "title": "",
            "description": ig_desc,
            "hashtags": ig_topics,
            "tags": "",
        },
        "tiktok": {
            "platform": "TikTok",
            "title": tt_title,
            "description": tt_desc,
            "hashtags": tt_hashtags,
            "tags": tt_tags,
        },
    }
    if cfg.get("platform") == "tiktok_shop":
        for p in platforms.values():
            all_text = "\n".join([p["title"], p["description"], p["hashtags"], p["tags"]])
            if re.search(r"https?://|www\.|\b(?:link in bio|puggyroom\.com|puggy\.room)\b", all_text, re.I):
                raise Rejected("TikTok Shop 文案不能包含站外链接或 link in bio 引导")
    return platforms


def unified_draft_schema(cfg):
    """Unified 4-platform + music draft schema for ALL Normal Mode projects."""
    def record(properties):
        return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)

    string = {"type": "string"}
    fields = dict(
        platforms=four_platform_schema(),
        music=dict(type="string", enum=["enabled", "backup"]),
        cues=dict(type="array", items=record(dict(segment=string, at=string, action=string))),
    )
    need_suno = cfg.get("copy_format") == "instrumental_v1" or any(
        isinstance(f, dict) and f.get("key") in LEGACY_KEYS for f in (cfg.get("additional_fields") or [])
    )
    if need_suno:
        fields["tempoBpm"] = dict(type="integer", minimum=10, maximum=999)
        fields["suno_style"] = string
        fields["suno_exclude"] = string
    return record(fields)


def unified_draft_fields(reply, schema, cfg, *, aspect_ratio="9:16", chapters=None):
    """Validate and convert unified 4-platform draft reply into publish artifact content."""
    from jsonschema import Draft202012Validator
    from .structure import bind_windows
    windows = cfg.get("_segmentWindows")
    if isinstance(reply, dict):
        bind_windows(reply.get("cues"), windows)
    errors = []
    for problem in Draft202012Validator(schema).iter_errors(reply):
        path = ".".join(map(str, problem.absolute_path))
        errors.append(f"{path} {problem.message}".strip())
    if errors:
        raise ValueError("发布稿：" + "；".join(errors))
    platforms = normalize_four_platform_copy(
        reply["platforms"],
        aspect_ratio=aspect_ratio,
        chapters=chapters,
        cfg=cfg,
        segments=windows,
    )
    yt = platforms["youtube"]
    fb = platforms["facebook"]
    tags_list = [t.strip() for t in yt["tags"].split(",") if t.strip()]
    fields = {
        "platforms": platforms,
        "title": yt["title"],
        "body": fb["description"] or _clean_description(yt["description"]),
        "tags": tags_list,
        "music": reply.get("music") or "enabled",
        "cues": reply.get("cues") or [],
    }
    if "tempoBpm" in reply:
        fields["suno_style"] = score_style(reply["tempoBpm"], reply["suno_style"])
        fields["suno_exclude"] = reply["suno_exclude"].strip()
    if cfg.get("copy_format") == "instrumental_v1":
        check_score(fields)
    if windows is not None:
        cue_rows(fields["cues"], fields["music"], windows, cfg.get("copy_format") == "instrumental_v1")
    return fields


def check_score(fields):
    if not re.search(r"\b\d{2,3}\s*BPM\b", fields.get("suno_style", ""), re.I):
        raise Rejected("Style of Music 须写 BPM")
    if not re.search(r"\bvocals\b", fields.get("suno_exclude", ""), re.I):
        raise Rejected("Exclude Styles 须排除 vocals")


def build_unified_platforms(
    title,
    body,
    tags,
    *,
    extra_fields=None,
    fixed_tags=(),
    cfg=None,
    aspect_ratio="9:16",
    chapters=None,
):
    """Build SocialPublisher-aligned 4-platform copy (YouTube, Facebook, Instagram, TikTok).
    Shared by both Normal Mode (Stage 10) and Remake Mode (Step 5)."""
    extra = extra_fields or {}
    cfg = cfg or {}
    pure_desc = _clean_description(body)
    all_tags = unique_tags([*(fixed_tags or ()), *(tags or ())]) if (fixed_tags or tags) else []

    def pick_raw_topics(key, fallback_words):
        raw_val = extra.get(key)
        words = _split_candidates(raw_val) if raw_val else []
        if not words:
            words = list(fallback_words)
        return [*words, *(fixed_tags or ())]

    # YouTube: title <= 100 (no <>), description <= 5000 bytes (no <>, includes 16:9 chapters + 3-5 #hashtags at end), backend Tags <= 500 official formula
    yt_title = sanitize_youtube_text(title)[:100]
    yt_inline_hashtags = _format_hashtags(pick_raw_topics("public_topics", all_tags), limit=5)
    yt_parts = [sanitize_youtube_text(pure_desc)]
    if str(aspect_ratio or "").strip() == "16:9" and chapters:
        ch_block = format_chapters_block(chapters)
        if ch_block:
            yt_parts.append(ch_block)
    if yt_inline_hashtags:
        yt_parts.append(yt_inline_hashtags)
    yt_desc = "\n\n".join(p for p in yt_parts if p)
    while len(yt_desc.encode("utf-8")) > 5000:
        yt_desc = yt_desc[:-20].rstrip()
    yt_tags_str = trim_youtube_tags(all_tags, limit=500)

    # Facebook: title <= 255 (regular video only; Reels ignores), pure description, 3-5 bare space-separated topic tags (NO '#')
    fb_title = str(title or "").strip()[:255]
    fb_topics = format_plain_topics(pick_raw_topics("facebook_topics", _split_candidates(extra.get("public_topics")) or all_tags), max_count=5)

    # Instagram: NO independent title, Caption + appended hashtags <= 2200 chars, <= 5 bare space-separated topic tags (NO '#')
    ig_topics = format_plain_topics(pick_raw_topics("instagram_topics", _split_candidates(extra.get("facebook_topics")) or all_tags), max_count=5)
    ig_budget = max(200, 2200 - len(ig_topics) - 20)
    ig_caption = pure_desc[:ig_budget].rstrip()

    # TikTok: manual publishing
    tt_desc = re.sub(r"https?://\S+|www\.\S+", "", pure_desc).strip() if cfg.get("platform") == "tiktok_shop" else pure_desc
    tt_hashtags = _format_hashtags(pick_raw_topics("tiktok_topics", all_tags), limit=5)

    return {
        "youtube": {
            "platform": "YouTube",
            "title": yt_title,
            "description": yt_desc,
            "hashtags": "",
            "tags": yt_tags_str,
        },
        "facebook": {
            "platform": "Facebook",
            "title": fb_title,
            "description": pure_desc[:63000],
            "hashtags": fb_topics,
            "tags": "",
        },
        "instagram": {
            "platform": "Instagram",
            "title": "",
            "description": ig_caption,
            "hashtags": ig_topics,
            "tags": "",
        },
        "tiktok": {
            "platform": "TikTok",
            "title": str(title or "").strip()[:100],
            "description": tt_desc,
            "hashtags": tt_hashtags,
            "tags": ", ".join(all_tags[:12]),
        },
    }


def format_unified_platforms_markdown(platforms):
    """Render SocialPublisher-aligned 4-platform copy as clearly separated copyable blocks."""
    order = ("youtube", "facebook", "instagram", "tiktok")
    blocks = []
    for key in order:
        item = platforms.get(key)
        if not item:
            continue
        label = PLATFORM_LABELS.get(key, key)
        parts = [f"### {label}"]
        if item.get("title"):
            t_lbl = "标题（仅普通视频用，Reels 不填）" if key == "facebook" else "标题"
            parts.append(f"**{t_lbl}**\n```text\n{item['title']}\n```")
        if item.get("description"):
            d_lbl = "文案（Caption）" if key == "instagram" else "描述"
            parts.append(f"**{d_lbl}**\n```text\n{item['description']}\n```")
        if item.get("hashtags"):
            h_lbl = "话题标签（不带 #，空格分隔）" if key in ("facebook", "instagram") else "话题（Hashtags）"
            parts.append(f"**{h_lbl}**\n```text\n{item['hashtags']}\n```")
        if item.get("tags"):
            tg_lbl = "后台标签（Tags · ≤500字符）" if key == "youtube" else "关键词（Tags）"
            parts.append(f"**{tg_lbl}**\n```text\n{item['tags']}\n```")
        blocks.append("\n\n".join(parts))
    return "\n\n---\n\n".join(blocks)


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
    return tuple(values)


def package_cues(cues,original,current):
    """Carry an authored cue's relative position into its segment's delivery window."""
    prior={s['segment']:s['at'] for s in original['segments']}
    actual={s['segment']:s['at'] for s in current['segments']}
    result=[]
    for cue in cues:
        sid=cue.get('segment')
        if sid in prior and sid in actual and prior[sid]!=actual[sid]:
            points=check_cue_time(cue,dict(segment=sid,at=prior[sid]))
            start,end=map(cue_time_ms,prior[sid].split('–'))
            new_start,new_end=map(cue_time_ms,actual[sid].split('–'))
            mapped=[new_start+round((t-start)*(new_end-new_start)/(end-start)) for t in points]
            cue=dict(cue,at='–'.join(f'{t//60000:02}:{t//1000%60:02}.{t%1000:03}' for t in mapped))
        result.append(cue)
    return result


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
