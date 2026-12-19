"""Publication-stage judgments: edit the copy, inherit adopted production work."""
import json
import re

from .stages import WRITABLE

PROTOCOL = 1
INSTRUCTION = (
    '【发布文案审核范围】你只审当前 content 的四平台发布文案（platforms 内的 YouTube、Facebook、Instagram、TikTok 各自标题、描述、话题、后台 Tags，以及 16:9 横屏长视频的章节时间戳）、'
    '配乐说明（suno_style、suno_exclude、music）和音乐对位（cues）。'
    'adoptedContext 是已经采用的故事摘要与分段时窗，只用于核对文案是否准确、配乐是否对应；不是待审核稿。'
    '继承已采用的故事、剧本、素材、分镜及提示词结论，不重新评价镜头动作、猫的姿态、道具、机位或素材质量，'
    '不得要求修改 publishBasis、adoptedContext、上游正文或重跑已完成部分。'
    '核对四平台各自是否贴合本集真实剧情且符合平台硬标准：先看 adoptedContext.aspectRatio 与 requiresYoutubeChapters，'
    '仅 16:9 横屏长视频要求 YouTube 描述附带 00:00 章节时间戳；9:16 等非 16:9 竖屏/短视频禁止加章节时间戳，绝不得以缺章节为由退回。'
    'YouTube 标题≤100字无<>、描述末尾带3-5个#话题、后台Tags≤500字；'
    'Facebook 描述不含#且话题3-5个不带#；Instagram 无标题、Caption不含#、话题严格≤5个不带#；TikTok 含标题/简介/话题/关键词。去掉无关热点、误导词、虚构活动及同义堆叠。'
    '本阶段内容没有实际问题即 adopt；需要修改时，仅退回本阶段有问题的字段。'
    'revise 必须另附 fixes 数组，每项为 {"field":"本阶段可写字段",'
    '"quote":"当前该字段中的准确原文","instruction":"只修改该字段的具体改法"}。'
    '修改 platforms 时每项另写 platform（youtube、facebook、instagram、tiktok）和 key（实际栏目名）。'
    '修改 cues 时注明 row（从 1 开始的对位行号），行号和引文须指向同一项。'
    '修改 extraFields 时用 key 指定子项。'
    '缺失或空字段可用空 quote 说明补什么；不能把参考资料中的句子当成当前发布稿引文。'
    'reason 说明本阶段采用或退回理由，不加入上游重审要求。'
)


def material(wb, db, cid, eid, version, settings):
    cfg, basis = wb._publish_version_basis(db, eid, version['id'] if version.get("source_run_id") else None)
    aspect_ratio = str(basis.get('aspectRatio') or '9:16').strip() or '9:16'
    # Do not send script prose or shot actions as review targets. Timing and
    # native audio flags are enough to check the copy's music cues against it.
    context = dict(synopsis=basis.get('synopsis', ''), versions=basis.get('versions', {}),
                   aspectRatio=aspect_ratio, requiresYoutubeChapters=(aspect_ratio == '16:9'),
                   segments=[{k: row[k] for k in ('segment', 'at', 'nativeBgm', 'silent') if k in row}
                             for row in basis.get('segments', [])])
    history = []
    for row in db.execute("SELECT reason,detail FROM ai_decision WHERE continuous_id=? AND stage='publish' "
                          "AND kind='expert_judgment' ORDER BY rowid", (cid,)):
        detail = json.loads(row['detail'])
        if detail.get('publishReviewProtocol') == PROTOCOL and detail.get('decision') == 'revise':
            history.append(row['reason'])
    return dict(version=version['id'], stage='publish', publishReviewProtocol=PROTOCOL,
                content={k: v for k, v in version['content'].items() if k in WRITABLE['publish']},
                adoptedContext=context, settings=settings, publishSettings=cfg,
                writableFields=list(WRITABLE['publish']),
                revisionHistory=dict(completedRounds=len(history), recentReasons=history[-3:]))


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


_CHAPTER_HINT = re.compile(r'(?:章节|时间戳|chapters?|timestamps?|00:00)', re.I)
_CHAPTER_REMOVE = re.compile(r'(?:删除|去掉|移除|去除|删掉|remove|delete|strip)', re.I)


def platform_fields(content):
    """Use stored column names. Facebook and Instagram call hashtags 'topics' on intake."""
    from .publishintake import FIELDS
    result = {}
    for site, fields in FIELDS.items():
        row = content.get('platforms', {}).get(site) or {}
        for key in sorted(fields):
            if key == 'topics' and 'topics' not in row:
                key = 'hashtags'
            result[site+'.'+key] = row.get(key, '')
    return result


def selected_columns(doc, ids):
    columns = platform_fields(doc)
    result = {}
    for path in ids:
        site, key = path.split(".")
        result.setdefault(site, {})[key] = columns[path]
    return result


def score_fields(values, keys):
    """Older writers put the two reserved score fields inside extraFields."""
    extra = values.get("extraFields")
    if not isinstance(extra, dict):
        return values
    result = dict(values)
    rest = dict(extra)
    for field in ("suno_style", "suno_exclude"):
        if field in keys and field in rest:
            if field in result and result[field] != rest[field]:
                raise ValueError("同一配乐字段收到两种内容：" + field)
            result[field] = rest.pop(field)
    if rest or not extra:
        result["extraFields"] = rest
    else:
        result.pop("extraFields")
    return result


def merge_columns(doc, patch, ids):
    if not isinstance(patch, dict):
        raise ValueError("请按平台和栏目提交发布稿修改")
    result = dict(doc["platforms"])
    for path in ids:
        site, key = path.split(".")
        row = patch.get(site)
        names = [key]
        if site in ("facebook", "instagram") and key in ("topics", "hashtags"):
            names = ["topics", "hashtags"]
        values = [row[n] for n in names if isinstance(row, dict) and n in row]
        if not values or any(not isinstance(v, str) or v != values[0] for v in values):
            raise ValueError("缺少或无法唯一确定点名的发布栏目：" + path)
        result[site] = dict(result.get(site, {}), **{key: values[0]})
    return result


def sync_aliases(doc, merged, scope):
    """Keep the three legacy summary fields and their delivered columns in sync."""
    if not doc.get("platforms"):
        return
    platforms = dict(merged["platforms"])
    for alias, site, key in (("title", "youtube", "title"), ("body", "facebook", "description"),
                             ("tags", "youtube", "tags")):
        if site + "." + key in (scope.get("platforms") or []):
            value = platforms[site][key]
            if alias == "tags":
                value = [s.strip() for s in value.split(",") if s.strip()]
            if alias in scope and merged.get(alias) != value:
                raise ValueError("摘要与对应发布栏目内容冲突：" + alias)
            if alias in doc:
                merged[alias] = value
        elif alias in scope and merged.get(alias) != doc.get(alias):
            value = merged[alias]
            if alias == "tags" and isinstance(value, list):
                value = ", ".join(value)
            if not isinstance(value, str):
                raise ValueError("发布栏目须为文本：" + alias)
            platforms[site] = dict(platforms[site], **{key: value})
    merged["platforms"] = platforms


def target(fix, content):
    field, quote = fix["field"], fix["quote"]
    if field == 'cues' and content.get('cues'):
        row = fix.get('row')
        if row is not None and (type(row) is not int or not 1 <= row <= len(content['cues'])):
            raise ValueError("音乐对位行号超出当前稿")
        matches = [i for i, cue in enumerate(content['cues'], 1)
                   if (row is None or row == i) and quote and any(quote in text for text in _strings(cue))]
        if len(matches) != 1:
            raise ValueError("请提供与引文一致的唯一音乐对位行号 row")
        return str(matches[0])
    if field == "platforms" and content.get("platforms"):
        columns = platform_fields(content)
        site = fix.get('platform')
        key = fix.get('key')
        # Older decisions may put the literal platform name in the instruction.
        if not site:
            sites = set(re.findall(r"\b(youtube|facebook|instagram|tiktok)\b", fix['instruction'].lower(), re.ASCII))
            if len(sites) == 1:
                site = sites.pop()
        matches = []
        for path, text in columns.items():
            platform, column = path.split(".")
            if site is not None and site != platform:
                continue
            if key is not None and key != column and not (
                    platform in ("facebook", "instagram") and {key, column} == {"hashtags", "topics"}):
                continue
            if isinstance(text, str) and (quote in text if quote.strip() else not text.strip()):
                matches.append(path)
        if len(matches) != 1:
            raise ValueError("请为发布稿引文指定唯一对应的 platform 和 key")
        return matches[0]
    if field == 'extraFields' and content.get('extraFields'):
        matches = [k for k, v in content[field].items() if (fix.get("key") in (None, k))
                   and isinstance(v, str) and (quote in v if quote.strip() else not v.strip())]
        if len(matches) != 1:
            raise ValueError("扩展发布字段须点名与引文一致的 key")
        return matches[0]
    return None


def repair_scope(fixes, content):
    scope = {}
    for fix in fixes:
        key = target(fix, content)
        field = fix["field"]
        if key is None:
            scope[field] = None
        elif key not in scope.setdefault(field, []):
            scope[field].append(key)
    return scope


def validate_fixes(answer, content, *, aspect_ratio=None):
    if answer.get('action') != 'revise':
        return []
    fixes = answer.get('fixes')
    if not isinstance(fixes, list) or not fixes:
        return ['发布返修须在 fixes 中指出当前发布稿的具体字段与原文；不得重审已采用的分镜']
    ratio = str(aspect_ratio).strip() if aspect_ratio is not None else ''
    for fix in fixes:
        if not isinstance(fix, dict) or fix.get('field') not in WRITABLE['publish']:
            return ['fixes.field 只能是发布文案本阶段可写字段，不能修改上游或参考资料']
        if not isinstance(fix.get('instruction'), str) or not fix['instruction'].strip():
            return ['发布字段返修须写明具体改法']
        if ratio and ratio != '16:9' and fix['field'] in ('platforms', 'body'):
            instr = fix['instruction']
            if _CHAPTER_HINT.search(instr) and not _CHAPTER_REMOVE.search(instr):
                return [f'本集画幅为 {ratio}（非 16:9 横屏长视频），不适用 YouTube 章节时间戳要求；不得以缺章节退回发布文案']
        quote = fix.get('quote')
        if not isinstance(quote, str):
            return ['返修须提供当前栏目原文']
        try:
            if target(fix, content) is not None:
                continue
        except (ValueError, TypeError) as exc:
            return [str(exc)]
        texts = list(_strings(content.get(fix['field'])))
        if not isinstance(quote, str) or (quote.strip() and not any(quote in text for text in texts)):
            return ['返修引文须来自当前发布稿对应字段，不能引用已采用分镜的动作']
        if not quote.strip() and any(text.strip() for text in texts):
            return ['非空发布字段须指出当前稿中的准确原文']
    return []


def repair_reason(answer):
    # Only the validated, field-bound requests become writer instructions.
    return '\n'.join(f"{fix['field']}：原文 {fix['quote']!r}；{fix['instruction']}" for fix in answer['fixes'])
