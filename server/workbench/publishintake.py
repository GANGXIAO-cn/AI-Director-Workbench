"""Explicit platform and field boundaries only. Never syndicate generic copy."""
import json
import re

from jsonschema import Draft202012Validator

from .intake import unique_pairs
from .publishing import four_platform_schema, PLATFORM_LABELS
from .segmentintake import unbox

FIELDS = {key:set(obj['properties']) for key,obj in four_platform_schema()['properties'].items()}
ALIAS = {'标题':'title','描述':'description','正文':'description','文案':'description','caption':'description',
         '简介':'description','后台标签':'tags','关键词':'tags','话题标签':'topics','话题':'topics',
         '曲速':'tempoBpm','配乐动作':'cues','故事标题':'storyTitle','配乐':'music'}
TOP = {k.lower():k for k in ('music','cues','tempoBpm','suno_style','suno_exclude','storyTitle')}
OFFSITE = re.compile(r'https?://|www\.|\b(?:link in bio|puggyroom\.com|puggy\.room)\b',re.I)


def markdown(text, *, remake=False):
    platforms, extra, blocks = {}, {}, {}
    platform = field = None
    fenced = False
    for line in text.splitlines():
        if line.strip().startswith('```'):
            fenced = not fenced
            continue
        if fenced:
            if field:
                blocks[field][-1].append(line)
            continue
        clean = line.strip()
        if clean == '---':
            field = platform = None
            continue
        label = re.sub(r'^#{1,6}\s+','',clean).replace('**','')
        head,colon,inline = re.match(r'^([^:：]*)([:：]?)(.*)$',label).groups()
        name=re.sub(r'（[^）]*）$','',head.strip()).strip().lower()
        if not inline.strip() and name in (*PLATFORM_LABELS,'music','配乐','音乐'):
            platform = name if name in FIELDS else None
            field = None
            continue
        key=ALIAS.get(name,TOP.get(name,name))
        if key=='topics' and platform=='tiktok':
            key='hashtags'
        if (colon or clean.startswith(('#','**'))) and (key in TOP.values() or key in FIELDS.get(platform,())):
            field=(None if key in TOP.values() else platform,key)
            value = re.sub(r'^\s*\*\*','',re.split('[:：]',line,maxsplit=1)[1]).strip() if colon else ''
            blocks.setdefault(field,[]).append([value] if value else [])
        elif clean.startswith('# ' ) or re.match(r'^#{2,6}\s+',clean):
            field=platform=None
        elif field:
            blocks[field][-1].append(line)
    if fenced:
        raise ValueError('发布稿分栏未完整结束')
    for (group,key),sections in blocks.items():
        values={('\n'.join(lines)).strip() for lines in sections}
        if len(values)!=1:
            continue
        value=values.pop()
        if key in ('cues','tempoBpm'):
            try:
                value=json.loads(value,object_pairs_hook=unique_pairs)
            except ValueError:
                continue
        dest=platforms.setdefault(group,{}) if group else extra
        dest[key]=value
    return {**extra,**platforms} if remake else dict(extra,platforms=platforms)


def read(raw, *, remake=False):
    if not isinstance(raw,str):
        return raw
    text=unbox(raw)
    if text.startswith(('{','[')):
        return json.loads(text,object_pairs_hook=unique_pairs)
    return markdown(text,remake=remake)


def partition(value,schema,cfg,path=''):
    """Build the exact correction schema and keep only validated leaves."""
    if schema.get('type')!='object':
        ok=Draft202012Validator(schema).is_valid(value)
        if isinstance(value,str):
            if path.endswith('.description') or path.endswith('youtube.title'):
                ok=ok and bool(value.strip())
            if cfg.get('platform')=='tiktok_shop' and OFFSITE.search(value):
                ok=False
        return (value,None,[]) if ok else (None,schema,[path])
    good,missing,paths={},{},[]
    for key,sub in schema['properties'].items():
        child=value.get(key) if isinstance(value,dict) else None
        valid,required,errors=partition(child,sub,cfg,(path+'.'+key).strip('.'))
        if valid is not None and valid!={}:
            good[key]=valid
        if required:
            missing[key]=required
            paths.extend(errors)
    remaining=dict(schema,properties=missing,required=list(missing)) if missing else None
    return good,remaining,paths


def merge(kept,correction):
    if not isinstance(correction,dict):
        return correction
    result=dict(correction)
    for key,value in kept.items():
        if isinstance(value,dict):
            result[key]=merge(value,correction.get(key,{}))
        else:
            result[key]=value
    return result
