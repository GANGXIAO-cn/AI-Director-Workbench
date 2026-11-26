"""Select the edition's explicit visual reference sections for GPT Image and H3."""
import re

from .errors import Rejected

SCOPE = ("风格只影响光色、成像质感与构图。故事地点、时间、天气、人物身份、服装、动作、商品的结构、"
         "材质和本色均以本集采用稿及实际参考图为准。色值是环境影调参考，不按色卡比例重涂人物或商品。"
         "只利用既有场景的光源与物件完成视觉处理，不新增场景、设施、人物、道具或画面文字；"
         "构图服从镜头观看任务，不改变动作、段序、时长或声音。")
BODY = "色卡主文档.md"
IMAGE = "prompts/conversational_prompts.md"
VIDEO = "prompts/video_prompts.md"
LEGACY_IMAGE = "prompts/stable_diffusion_prompts.md"

# A finite visual vocabulary, not a blacklist of genres. Unstructured source
# sentences never reach generation. Unknown prose stays in the source library.
VISUAL_TERMS = {
    'lighting': {
        '中高对比': ('中高对比',), '中低对比': ('中低对比',),
        '高对比': ('高对比', '高反差'), '低对比': ('低对比', '低反差'),
        '冷暖对比': ('冷暖对比', '冷暖对峙'), '冷色影调': ('冷调', '冷色调', '冷灰蓝基调'),
        '暖色影调': ('暖调', '暖色调'), '低饱和': ('低饱和',), '高饱和': ('高饱和',),
        '柔和光影过渡': ('柔光', '柔和光', '柔和过渡'),
        '清晰光影边界': ('硬光', '硬质光'),
        '高调影像': ('高调影像', '高调照明'), '低调影像': ('低调影像', '低调照明'),
    },
    'texture': {
        '轻微胶片颗粒': ('胶片颗粒', '胶片质感'),
        '细腻微表面细节': ('细腻质感', '细腻纹理', '清晰细节'),
        '柔和成像': ('柔焦', '柔和成像'), '清晰成像': ('锐利成像', '高锐度'),
        '轻微光晕': ('柔和光晕', '轻微光晕'),
        '表层绘画笔触': ('油画笔触',), '表层水彩晕染': ('水彩晕染',),
        '表层纸张颗粒': ('纸张颗粒',),
    },
    'composition': {
        '对称布局': ('对称',), '画面留白': ('留白',), '中心布局': ('中心构图', '居中构图'),
        '三分布局': ('三分构图', '三分法'), '纵深层次': ('纵深', '前中后景'),
        '既有轮廓形成框景': ('框中框', '画框', '对称框架'),
        '斜线布局': ('倾斜构图', '对角线构图'),
        '画面两侧视觉呼应': ('反射镜像', '镜像构图'),
    },
}


def visual_parameters(text, colors):
    """Copy exact colour values and recognised visual primitives, never source prose."""
    primary=[]
    for color in colors:
        value=color.get('hex', '') if isinstance(color,dict) else ''
        if isinstance(value,str) and re.fullmatch(r'#[A-Fa-f0-9]{6}',value) and value.upper() not in [c['hex'] for c in primary]:
            entry=dict(hex=value.upper())
            ratio=color.get('ratio')
            if type(ratio) in (int,float) and 0 < ratio <= 1:
                entry['ratio']=ratio
            primary.append(entry)
    # Source clauses can contain negative examples; they do not enable traits.
    clauses=[c for c in re.split(r'[，,；;。\n\r]',text) if not re.search(r'不|避免|禁止|勿',c)]
    traits={kind:[] for kind in VISUAL_TERMS}
    aliases={alias:(kind,label) for kind,terms in VISUAL_TERMS.items() for label,names in terms.items() for alias in names}
    pattern='|'.join(re.escape(s) for s in sorted(aliases,key=len,reverse=True))
    for clause in clauses:
        for hit in re.finditer(pattern,clause):
            kind,label=aliases[hit[0]]
            if label not in traits[kind]:traits[kind].append(label)
    return dict(colors=primary[:12],**traits)


def legacy_parameters(card):
    text='\n'.join(str(card.get(k) or '') for k in ('visual','image','video'))
    # v1/v2 snapshots stored colours in the presentation text only.
    colors=[]
    for value,ratio in re.findall(r'(#[A-Fa-f0-9]{6})(?:\s*[（(]([0-9.]+)%[）)])?',card.get('visual','')):
        color=dict(hex=value)
        if ratio:color['ratio']=float(ratio)/100
        colors.append(color)
    return visual_parameters(text,colors)


def parameter_text(parameters):
    parts=[]
    if parameters['colors']:
        colors=[c['hex']+(f"（参考权重 {c['ratio']:.0%}）" if 'ratio' in c else '') for c in parameters['colors']]
        parts.append('环境影调色值：'+'、'.join(colors))
    for kind,label in (('lighting','光影'),('texture','成像质感'),('composition','构图')):
        if parameters.get(kind):parts.append(label+'：'+'、'.join(parameters[kind]))
    parts.append('材质细节只增强实际物体已有的表面特征，不能把一种材质改成另一种；不得改变商品本色和结构。')
    return '\n'.join(parts)


def section(text, title, *, fenced=False):
    """Return an exact text slice and its original one-based, inclusive line range."""
    lines = text.splitlines(keepends=True)
    headings = [(i, len(m[1]), m[2]) for i, line in enumerate(lines)
                if (m := re.fullmatch(r"(#{1,6})[ \t]+(.+)", line.strip()))]
    for index, (start, level, name) in enumerate(headings):
        if not re.fullmatch(title, name):
            continue
        end = next((i for i, depth, _ in headings[index+1:] if depth <= level), len(lines))
        start += 1
        if fenced:
            opening = next((i for i in range(start, end) if lines[i].strip() in ('```text', '```')), None)
            if opening is None:
                return None
            start = opening + 1
            closing = next((i for i in range(start, end) if lines[i].strip() == '```'), None)
            if closing is None:
                return None
            end = closing
        while start < end and not lines[start].strip():
            start += 1
        while end > start and lines[end-1].strip() in ("", "---"):
            end -= 1
        if start < end:
            return dict(text="".join(lines[start:end]).rstrip("\r\n"), heading=name, firstLine=start+1, lastLine=end)
    return None


def prompt_excerpt(prompts, path, heading, label, custom=False):
    text = prompts.get(path, "")
    if not text.strip():
        return "", None
    if custom:
        return text, dict(path=path, heading="用户填写", firstLine=1, lastLine=len(text.splitlines()))
    part = section(text, heading, fenced=True)
    if not part:
        raise Rejected(f"找不到{label}的提示词片段，请核对 {path}")
    return part.pop("text"), dict(path=path, **part)


def snapshot_inputs(card, custom=False):
    colors = card["palette"]
    prompts = card["prompts"]
    image_file = LEGACY_IMAGE if custom and IMAGE not in prompts else IMAGE
    def source_excerpt(path, heading):
        text=prompts.get(path,'')
        part=section(text,heading,fenced=True) if text and not custom else None
        if part:return part['text'],dict(path=path,**{k:v for k,v in part.items() if k!='text'},transformed=True)
        return text,dict(path=path,heading='视觉参数来源（不直接执行原文）',firstLine=1,lastLine=max(1,len(text.splitlines())),transformed=True) if text else None
    image,image_source=source_excerpt(image_file,r"(?:一、)?通用描述段.*")
    video,video_source=source_excerpt(VIDEO,r"(?:四、)?MiniMax H3(?:（海螺）)?")
    text='\n'.join([card.get('body',''),card.get('summary',''),image,video])
    parameters=visual_parameters(text,[*colors['primary'],*colors.get('emotional',[])])
    visual=parameter_text(parameters)
    return dict(scope=SCOPE,visual=visual,styleParameters=parameters,projectionVersion=3,
                image='仅在既定主体与背景内应用上述视觉参数；不增加内容。',
                video='仅在既定分镜内应用上述视觉参数；镜头动作、剪点、时长和声音沿用采用稿。',
                imageSource=image_source,videoSource=video_source)


def stage_card(card, stage, *, for_model=False):
    # Re-project old frozen cards in memory as well; do not rewrite historical
    # selections, receipts, or images to upgrade their generation inputs.
    parameters=card.get('styleParameters') if card.get('projectionVersion')==3 else legacy_parameters(card)
    if parameters is not None:
        parameters=dict(colors=visual_parameters('',parameters.get('colors',[]))['colors'],
                        **{kind:[v for v in parameters.get(kind,[]) if v in terms] for kind,terms in VISUAL_TERMS.items()})
    visual=parameter_text(parameters)
    result=dict(scope=SCOPE,visual=visual,styleParameters=parameters,projectionVersion=3)
    if card.get('id'):result['id']=card['id']
    kind='image' if stage=='assets' else 'video'
    result[kind]=('仅在既定主体与背景内应用上述视觉参数；不增加内容。' if kind=='image' else
                  '仅在既定分镜内应用上述视觉参数；镜头动作、剪点、时长和声音沿用采用稿。')
    if not for_model:
        result.update({k:card[k] for k in ('id','name','source','sourceBundle','sha256','fileHashes') if k in card})
        result[kind+'Source']=card.get(kind+'Source')
    return result
