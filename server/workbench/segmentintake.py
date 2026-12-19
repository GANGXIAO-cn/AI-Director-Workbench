"""Read a single official H3 manuscript. Only the frozen assignment supplies IDs."""
import json
import re

from .h3rework import shot_ranges, shot_window_mapping
from .intake import legacy_value, unique_pairs
from .officialh3 import QUOTED_LITERAL

# Keep spoken lines and quoted signs in their common reading order.
_LOCKED = re.compile(r"<d>[\s\S]*?</d>|" + QUOTED_LITERAL.pattern)

TRAILER = """直接交这一段的完整 H3 英文正文。从 subject_definitions: 起笔，在 detailed_description: 下按播放顺序逐镜另起一行，用 [Shot 1]、[Shot 2] 等连续编号。保留连续镜头关系、原语言对白、画面文字和实际图片顺序。评语不进入正文。
写出 overall_soundscape: 与 non_diegetic_music:。如需附注，正文结束后另起一行写独立标题。
【声音明细】可逐行列全静音、原生配乐、环境声、对白。环境声和对白每条一行。未另列环境声时沿用正文声音原文。
【工作台备注】只放本段说明。
【制作补充】只在新增事实时提交 subject、statement、scenes 的对象数组。无附注直接结束。"""

HAPPY_TRAILER = """直接交这一段的完整英文正文。依次用 Reference media:、Story and camera:、Shots:、Sound: 和 Music:。素材每行从 Image 1、Video 1 或 Audio 1 等实际编号开始，按类别分别从 1 编号。每个分镜窗口独占一行，如 [Shot 1] 0–2 s | The cat turns. 同镜延续只写下一时间段与动作，如 2–3 s | He stops. 切镜再写 [Shot 2]。原语言对白和画面文字用引号。保留既定声音，关闭配乐时写 Music: None。附注可在正文后另起一行写独立标题。
""" + TRAILER[TRAILER.index("【声音明细】"):]

HEAD = re.compile(r'^【(声音明细|工作台备注|制作补充)】[ \t]*\r?$', re.M)
AUDIO = re.compile(r'^(overall_soundscape|non_diegetic_music|Sound|Music):[ \t]*', re.M)


def unbox(raw):
    text = raw.strip()
    match = re.fullmatch(r'```(?:text|txt|markdown|json)?[ \t]*\r?\n(.*?)\r?\n```',text,re.S|re.I)
    return match[1] if match and '```' not in match[1] else text


def split_body(raw):
    text = unbox(raw)
    happy = text.startswith('Reference media:')
    if len(re.findall(r'^Reference media:' if happy else r'^subject_definitions:',text,re.M)) != 1:
        raise ValueError('须提供本段唯一的英文正文')
    music = re.search(r'^Music:' if happy else r'^non_diegetic_music:',text,re.M)
    heads = []
    for m in HEAD.finditer(text):
        if not music or m.start()<music.end():
            continue
        prefix = text[:m.start()]
        if prefix.count('```')%2 or len(re.findall(r'(?<!\\)"',prefix))%2 or any(
                prefix.count(a)!=prefix.count(b) for a,b in [('“','”'),('「','」'),('『','』')]):
            continue
        heads.append(m)
    parts = {}
    for i,m in enumerate(heads):
        block = text[m.end():heads[i+1].start() if i+1<len(heads) else None].strip()
        if m[1] in parts and parts[m[1]]!=block:
            raise ValueError('同一栏目有多个不同版本：'+m[1])
        parts[m[1]]=block
    return unbox(text[:heads[0].start()]) if heads else text, parts


def details(block):
    result = {}
    active = 'ambience' if re.match(r'^\s*[-*]\s+', block) else None
    for line in block.splitlines():
        if not line.strip():
            continue
        m = re.match(r'^\s*(全静音|原生配乐|环境声|音效|对白)\s*[:：]\s*(.*)',line)
        if m:
            active = {'全静音':'silent','原生配乐':'bgm','环境声':'ambience','音效':'ambience','对白':'dialogue'}[m[1]]
            line = m[2]
        if not active or not line.strip():
            continue
        if active in ('silent','bgm'):
            value = line.strip().lower()
            if value in ('是','有','true','yes','否','无','false','no','n/a'):
                result[active] = value in ('是','有','true','yes')
            active = None
        elif line.strip().upper()!='N/A':
            result.setdefault(active,[]).append(re.sub(r'^\s*[-*]\s+','',line))
    return result


def sound_for(text, explicit, seed, original=None):
    if original is not None:
        return original
    sound = dict(dict(bgm=False,silent=False,dialogue=[],ambience=[]),**seed)
    sections = list(AUDIO.finditer(text))
    for i,m in enumerate(sections):
        if sum(h[1]==m[1] for h in sections)!=1:
            continue
        value = text[m.end():sections[i+1].start() if i+1<len(sections) else None].strip()
        if not value:
            continue
        if m[1] in ('non_diegetic_music', 'Music'):
            sound['bgm'] = value.upper() not in ('N/A','NONE','NO MUSIC','NO BGM')
        elif value.upper() == 'SILENT':
            sound['silent'] = True
            sound['ambience'] = []
        elif value.upper()!='N/A':
            sound['ambience'] = [value]
    sound.update({k:v for k,v in explicit.items() if k not in ('dialogue','ambience') or v})
    if seed.get('dialogue'):
        sound['dialogue'] = seed['dialogue']
    return sound


def preserve_audio(entry, original):
    """A visual revision inherits the accepted audio design and render settings."""
    for field in ('generation_settings','sound','beforeMute'):
        if field in original:
            entry[field]=original[field]
        elif field == 'beforeMute':
            entry.pop(field, None)
    previous=original.get('txt','')
    if not previous.startswith(('subject_definitions:', 'Reference media:')):
        return
    old=list(AUDIO.finditer(previous))
    new=list(AUDIO.finditer(entry['txt']))
    if old:
        if not new:
            raise ValueError('本次只改画面，须保留原稿声音栏目')
        entry['txt']=entry['txt'][:new[0].start()]+previous[old[0].start():]


def segment_document(value, sid):
    if isinstance(value, dict) and ('txt' in value or 'draft' in value):
        return dict(segments={sid:value})
    return value


def document(raw,sid,*,notes_only=False,legacy_notes=False):
    from .segmentwriting import repair_segment_document
    text = unbox(raw)
    if text.startswith(('{','[')):
        value=legacy_value(text)
        if value is None:
            value=repair_segment_document(text,sid)
        if not isinstance(value,dict):
            raise ValueError('本段原件缺少唯一完整的稿件')
        if notes_only and set(value)=={'before','after'}:
            return dict(notes=text)
        return segment_document(value, sid)
    if notes_only:
        if legacy_notes:
            return dict(notes=json.dumps(patch(text)))
        return dict(notes=text.removeprefix('【工作台备注】').strip())
    body, parts = split_body(text)
    result = dict(segments={sid:dict(txt=body,sound=details(parts.get('声音明细','')))})
    if parts.get('工作台备注'):
        result['notes']=parts['工作台备注']
    if parts.get('制作补充'):
        facts=json.loads(unbox(parts['制作补充']),object_pairs_hook=unique_pairs)
        result['supplements']=facts if isinstance(facts,list) else [facts]
    return result


def patch(text):
    m=re.fullmatch(r'(?:【原句】|原句[:：])\s*(.+?)\r?\n(?:【改句】|改句[:：])\s*(.+)',text.strip(),re.S)
    if not m:
        raise ValueError('请提供唯一原句和改句')
    return dict(before=m[1],after=m[2])


def named_shots(shots, request, *, single_segment, source=None):
    from .generationids import clauses
    result = []
    for part,skip in clauses(request):
        if not skip:
            result.extend(_mentioned(shots,part,single_segment,source))
    return list(dict.fromkeys(result))


_NUMBER = r'第\s*(\d+|[一二三四五六七八九十])\s*(?:个\s*)?镜(?!头以外)'
_PLAYBACK = re.compile(r'\[Shot\s+(\d+)\](?:\s*(\d+(?:\.\d{1,3})?)\s*[–—-]\s*'
                       r'(\d+(?:\.\d{1,3})?)\s*(?:s\b|秒))?',re.I|re.ASCII)


def _shot_ids(shots, part):
    return [s["id"] for s in shots if re.search(r'(?<![\w-])'+re.escape(s["id"])+r'(?![a-zA-Z0-9_-])',part,re.ASCII)]


def _mentioned(shots, part, local, source, *, has_original=False):
    ids = _shot_ids(shots,part)
    for marker in _PLAYBACK.finditer(part) if local else ():
        mapping = shot_window_mapping(source or '',shots)
        matches = [shots[i-1]["id"] for i,number in mapping.items() if number==int(marker[1])]
        if marker[2]:
            from decimal import Decimal
            start,end = Decimal(marker[2])*1000, Decimal(marker[3])*1000
            elapsed = 0
            timed = set()
            for shot in sorted(shots,key=lambda s:s.get("order",0)):
                following = elapsed + shot["duration_ms"]
                if (elapsed,following)==(start,end):
                    timed.add(shot["id"])
                elapsed = following
            matches = [key for key in matches if key in timed]
        if len(matches)>1 and ids:
            matches = [key for key in matches if key in ids]
        if has_original and len(matches)>1:
            ids.extend(matches)
            continue
        if len(matches)!=1:
            raise ValueError('播放镜号不能唯一对应本段分镜，请指定分镜号和原句')
        if matches[0] not in ids:
            ids.append(matches[0])
    for match in re.finditer(_NUMBER,part):
        prefix = part[:match.start()]
        rows = [s for s in shots if s.get("sourceSegment") and re.search(
            r'(?<![a-zA-Z0-9_-])'+re.escape(s["sourceSegment"])+r'\s*(?:的|[：:])?\s*$',prefix,re.I)]
        if not rows and not local:
            continue
        word = match[1]
        n = int(word) if word.isdecimal() else "一二三四五六七八九十".index(word)+1
        if not 1<=n<=len(rows or shots):
            raise ValueError('点名镜号不属于原拍摄段' if rows else '点名镜号不属于本段')
        ids.append((rows or shots)[n-1]['id'])
    return ids


_ORIGINAL = re.compile(r"(?:原句|原文)\s*[:：]?\s*(" + QUOTED_LITERAL.pattern + ")")


def revision_windows(plan, base, manifest):
    """Resolve every segment before the first dispatch. A source is a bound, not a list of edits."""
    from .generationids import clauses, locate, rows
    scope = set(manifest["promptSegments"])
    groups = rows(plan) if manifest.get("promptOrigin")!="system" else []
    text = manifest.get("promptDirective",manifest.get("promptInstruction",""))
    selected = manifest.get("promptShot")
    # Preserve an explicitly quoted original across clause splitting. Other quoted
    # text, including the proposed replacement, must not be parsed as instructions.
    originals = {}
    def remember(match):
        tag = f"原句#{len(originals)}#"
        originals[tag] = match[1][1:-1]
        return tag
    if manifest.get("promptOrigin")!="system":
        text = _ORIGINAL.sub(remember,text)
    instructions = list(clauses(text))
    if manifest.get("promptOrigin")!="system":
        shot_segments = {s["id"]:s["segment"] for s in plan.get("shots",[])}
        for part,skip in instructions:
            if not skip:
                local = {p["segment"] for p in locate(part,groups)} or scope
                referenced = _shot_ids(plan.get("shots",[]),part)
                if any(shot_segments[key] not in local for key in referenced):
                    raise ValueError("点名镜头不在指定段内，请核对段号和镜号")
    cuts = {}
    for sid in scope:
        shots = [s for s in plan.get("shots",[]) if s["segment"]==sid]
        original = base.get("segments",{}).get(sid,{})
        sources = {p["source"] for p in manifest.get("namedSources",[]) if p["segment"]==sid and "source" in p}
        ignored = {p["source"] for p in manifest.get("excludedSources",[]) if p["segment"]==sid and "source" in p}
        allowed = {s["id"] for s in shots if (not sources or s.get("sourceSegment") in sources)
                   and s.get("sourceSegment") not in ignored}
        required, excluded, limits = set(),set(),{}
        for part,skip in instructions:
            points = locate(part,groups)
            if points and all(p["segment"]!=sid for p in points):
                continue
            local = len(scope)==1 or {p["segment"] for p in points}=={sid}
            origins = {p["source"] for p in points if "source" in p and p["segment"]==sid}
            if not local and re.search(_NUMBER+r'|\[Shot\s+\d+\]',part,re.I):
                raise ValueError("点名镜头无法唯一对应分段，保留原稿")
            windows = shots
            if origins and re.search(_NUMBER,part):
                if len(origins)>1:
                    raise ValueError("请分别说明各原拍摄段要改的镜头")
                windows = [s for s in shots if s.get("sourceSegment") in origins]
            if groups:
                # The prefix here is a display label, already resolved above.
                windows = [{k:v for k,v in s.items() if k!="sourceSegment"} for s in windows]
            quoted = [value for tag,value in originals.items() if tag in part]
            ids = _mentioned(windows,part,local,original.get("txt"),has_original=bool(quoted))
            if quoted:
                if not local or original.get("prompt_format") not in ("h3_official","happywan"):
                    raise ValueError("点名原句无法唯一对应分段，保留原稿")
                candidates = set(ids or allowed) & allowed
                if selected:
                    candidates &= {selected}
                if origins:
                    candidates &= {s["id"] for s in shots if s.get("sourceSegment") in origins}
                source = original["txt"]
                spans = _edit_spans(source,shots,candidates)
                ids = []
                for phrase in quoted:
                    pos,key = _find_original(source,spans,phrase)
                    ids.append(key)
                    if not skip:
                        limits.setdefault(key,[]).append((pos,pos+len(phrase)))
            if not ids and origins:
                ids = [s["id"] for s in shots if s.get("sourceSegment") in origins and
                       s.get("action") and s["action"] in part]
                if len(ids)>1 and len(origins)==1:
                    raise ValueError("同一动作对应多个原镜，请指定镜号或唯一原句")
            (excluded if skip else required).update(ids)
        if selected:
            if required and required!={selected}:
                raise ValueError("文字点名的镜头与选区不符")
            required.add(selected)
        allowed -= excluded
        if required-allowed or (sources or ignored or excluded) and not allowed:
            raise ValueError("点名镜头与原拍摄段范围不符")
        if not required and not (sources or ignored or excluded):
            cuts[sid] = ([],[],[],{})
            continue
        bounds = []
        targets = set(required)
        for key in sources:
            group = {s["id"] for s in shots if s.get("sourceSegment")==key} & allowed
            if not group:
                raise ValueError("指定原拍摄段没有可改镜头")
            bounds.append(group)
            if not group & required:
                targets.update(group)
        if not targets and (ignored or excluded):
            if not any(not skip and re.search(r'改|调整|重写',clause) for clause,skip in clauses(text)):
                raise ValueError("只提到了参考或排除范围，请指定要改的镜头")
            targets = allowed
        cuts[sid] = ([s["id"] for s in shots if s["id"] in targets], required, bounds, limits)
    return cuts


def _edit_spans(source,shots,ids):
    ranges = shot_ranges(source)
    mapping = shot_window_mapping(source,shots)
    spans = []
    for index,shot in enumerate(shots,1):
        if shot['id'] not in ids:
            continue
        number = mapping[index]
        start,end = ranges[number]
        if list(mapping.values()).count(number)>1:
            if source.startswith('Reference media:'):
                from .videoformats import window_spans
                board = sorted(shots, key=lambda s:s.get('order',0))
                start, end = window_spans(source)[board.index(shot)][3:]
                spans.append((start,end,shot['id']))
                continue
            anchor = shot.get('txtAnchor')
            if not anchor or source[start:end].count(anchor)!=1:
                raise ValueError('连续镜头中缺少唯一的获准原句')
            start = source.index(anchor,start,end)
            end = start+len(anchor)
        spans.append((start,end,shot['id']))
    return spans


def check_revision(before, after, shots, window):
    """Validate an already assembled reply against the original windows, including on replay."""
    from difflib import SequenceMatcher
    from .reworkwindows import ranges
    targets, required, bounds, limits = window
    if not targets:
        return
    if before.get("refs") != after.get("refs") or before.get("prompt_format") != after.get("prompt_format"):
        raise ValueError("点名镜头的格式及参考图必须沿用原稿")
    source, text = before["txt"], after["txt"]
    original, current = ranges(source, shots), ranges(text, shots)
    spans = _edit_spans(source, shots, targets)
    allowed = [(a,b,key) for left,right,key in spans for a,b in limits.get(key, [(left,right)])]
    touched, covered = set(), set()
    pos = offset = 0
    for (left,right), (a,b) in sorted(set((original[i], current[i]) for i in original)):
        if source[pos:left] != text[offset:a] or left < pos or a < offset:
            raise ValueError("点名镜头以外的栏目、镜号与时间窗口须保留原稿")
        old, new = source[left:right], text[a:b]
        pos, offset = right, b
        if old == new:
            continue
        if _LOCKED.findall(old) != _LOCKED.findall(new):
            raise ValueError("改句不能变更锁定对白、画面文字或公共栏目")
        for op, i, j, _, _ in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if op == 'equal':
                continue
            owners = [(x, y, k) for x, y, k in allowed if x <= left+i <= left+j <= y and x < right and y > left]
            if len(owners) != 1:
                raise ValueError("本轮回复改动了未点名的镜头或原句")
            x, y, key = owners[0]
            touched.add(key)
            covered.add((x, y, key))
    if source[pos:] != text[offset:]:
        raise ValueError("点名镜头以外的栏目须保留原稿")
    if (set(required) - touched or any(not group & touched for group in bounds)
            or any((x, y, k) not in covered for k, pairs in limits.items() for x, y in pairs)):
        raise ValueError("仍有点名镜头、原拍摄段或原句缺少修改")


def _find_original(source,spans,before,shot_id=None):
    match = None
    for start,end,key in spans:
        if shot_id is not None and key!=shot_id:
            continue
        pos = source.find(before,start,end)
        if pos>=0:
            if match or source.find(before,pos+1,end)>=0:
                raise ValueError('原句无法唯一定位在点名镜头内')
            match = pos,key
    if not match or not before.strip():
        raise ValueError('原句无法唯一定位在点名镜头内')
    return match


def edit_shot(source,shots,ids,edits,*,fixed=(),required=None,bounds=(),limits=None):
    spans = _edit_spans(source,shots,ids)
    limits = limits or {}
    allowed = [(left,right,key) for a,b,key in spans for left,right in limits.get(key,[(a,b)])]
    if not isinstance(edits,list) or not edits:
        raise ValueError('须提供点名镜头的原句与改句')
    changes=[]
    for edit in edits:
        before,after = edit['before'],edit['after']
        if not all(isinstance(v,str) and v.strip() for v in (before,after)) or before==after:
            raise ValueError('须提供实际变更')
        if fixed:
            from .fixedvideo import revision
            after = revision(source, after, fixed)
            if before == after:
                raise ValueError('须提供实际变更')
        if re.search(r'(?m)^\[Shot \d+\]|^overall_soundscape:|^non_diegetic_music:|^Sound:|^Music:',after):
            raise ValueError('改句不能变更锁定对白、画面文字或公共栏目')
        pos,key = _find_original(source,allowed,before,edit.get("shotId"))
        changes.append((pos,pos+len(before),after,key))
    if any(not any(k==key and a<=left<right<=b for left,right,_,k in changes)
           for key,pairs in limits.items() for a,b in pairs):
        raise ValueError('仍有点名原句缺少修改')
    touched = {r[-1] for r in changes}
    if not set(ids if required is None else required).issubset(touched):
        raise ValueError('仍有点名镜头缺少修改')
    if any(not group & touched for group in bounds):
        raise ValueError('仍有点名原拍摄段缺少修改')
    # Check all edits together in the original window, including delimiters
    # outside a fragment supplied by the writer. Other windows stay byte-identical.
    for start,stop,key in sorted(spans,reverse=True):
        if key not in touched:
            continue
        old = revised = source[start:stop]
        end = stop
        for left,right,after,owner in sorted(changes,reverse=True):
            if owner != key:
                continue
            if right>end:
                raise ValueError('改句范围重叠')
            revised=revised[:left-start]+after+revised[right-start:]
            end=left
        if _LOCKED.findall(old) != _LOCKED.findall(revised):
            raise ValueError('改句不能变更锁定对白、画面文字或公共栏目')
        source=source[:start]+revised+source[stop:]
    return source
