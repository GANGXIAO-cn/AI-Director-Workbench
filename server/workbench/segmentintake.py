"""Read a single official H3 manuscript. Only the frozen assignment supplies IDs."""
import json
import re

from .h3rework import shot_ranges, shot_window_mapping, literal_text
from .intake import legacy_value, unique_pairs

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
    if 'generation_settings' in original:
        entry['generation_settings']=original['generation_settings']
    if 'sound' in original:
        entry['sound']=original['sound']
    previous=original.get('txt','')
    if not previous.startswith(('subject_definitions:', 'Reference media:')):
        return
    old=list(AUDIO.finditer(previous))
    new=list(AUDIO.finditer(entry['txt']))
    if old:
        if not new:
            raise ValueError('本次只改画面，须保留原稿声音栏目')
        entry['txt']=entry['txt'][:new[0].start()]+previous[old[0].start():]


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
        if 'txt' in value:
            return dict(segments={sid:value})
        return value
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
    # References embedded in system-supplied evidence are not revision instructions.
    request = re.split(r'\{|\[(?!Shot\s+\d+\])', request, 1, flags=re.I)[0]
    ids = [s['id'] for s in shots if re.search(r'(?<![\w-])'+re.escape(s['id'])+r'(?![a-zA-Z0-9_-])',request,re.ASCII)]
    if not ids:
        # Explicit original segment numbers refer to local 08 windows, even in a long 09 prompt.
        by_source = {}
        for shot in shots:
            if shot.get("sourceSegment"):
                by_source.setdefault(shot["sourceSegment"], []).append(shot)
        for sid, origin in by_source.items():
            pattern = r'(?<![a-zA-Z0-9_-])'+re.escape(sid)+r'\s*(?:的|[，,：:])?\s*第\s*(\d+)\s*(?:个\s*)?镜'
            for n in re.findall(pattern, request, re.I):
                if not 1 <= int(n) <= len(origin):
                    raise ValueError('点名镜号不属于原拍摄段')
                ids.append(origin[int(n)-1]["id"])
    if single_segment and not ids:
        for n in re.findall(r'\[Shot\s+(\d+)\]', request, re.I):
            mapping = shot_window_mapping(source or '', shots)
            matches = [index for index, number in mapping.items() if number == int(n)]
            if len(matches) != 1:
                raise ValueError('播放镜号不能唯一对应本段分镜，请指定分镜号和原句')
            ids.append(shots[matches[0]-1]['id'])
        for n in re.findall(r'第\s*(\d+)\s*(?:个\s*)?镜(?!头以外)',request):
            if not 1<=int(n)<=len(shots):
                raise ValueError('点名镜号不属于本段')
            ids.append(shots[int(n)-1]['id'])
    return list(dict.fromkeys(ids))


def edit_shot(source,shots,ids,edits):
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
    if not isinstance(edits,list) or not edits:
        raise ValueError('须提供点名镜头的原句与改句')
    changes=[]
    for edit in edits:
        before,after = edit['before'],edit['after']
        if not all(isinstance(v,str) and v.strip() for v in (before,after)) or before==after:
            raise ValueError('须提供实际变更')
        if literal_text(before)!=literal_text(after) or re.search(r'(?m)^\[Shot \d+\]|^overall_soundscape:|^non_diegetic_music:',after):
            raise ValueError('改句不能变更锁定对白、画面文字或公共栏目')
        matches=[(source.index(before,a,b),key) for a,b,key in spans
                 if edit.get('shotId',key)==key and source[a:b].count(before)==1]
        if len(matches)!=1:
            raise ValueError('原句无法唯一定位在点名镜头内')
        pos,key=matches[0]
        changes.append((pos,pos+len(before),after,key))
    if set(ids)!={r[-1] for r in changes}:
        raise ValueError('仍有点名镜头缺少修改')
    end=len(source)
    for left,right,after,_ in sorted(changes,reverse=True):
        if right>end:
            raise ValueError('改句范围重叠')
        source=source[:left]+after+source[right:]
        end=left
    return source
