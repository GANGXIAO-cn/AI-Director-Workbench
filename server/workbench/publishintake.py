"""Explicit platform and field boundaries only. Never syndicate generic copy."""
import json
import re
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass

from jsonschema import Draft202012Validator

from . import publishing
from .errors import Rejected
from .intake import unique_pairs
from .publishing import four_platform_schema, PLATFORM_LABELS
from .segmentintake import unbox
from .structure import bind_windows
from .storage import sha256_bytes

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


@dataclass
class CueRepair:
    """Index valid and broken cues individually, including multiple cues in one window."""
    original: list
    windows: list
    targets: set
    pending: set

    @staticmethod
    def clock(row, window):
        if not isinstance(row.get("at"), str):
            return None
        try:
            return publishing.check_cue_time(row, window)
        except Rejected:
            return None

    def apply(self, rows, *, partial=False):
        if not isinstance(rows, list):
            if not partial:
                raise ValueError("补正须交回待修的音乐对位")
            rows = []
        rows = deepcopy(rows)
        omitted = {i for i, r in enumerate(rows) if isinstance(r, dict) and not r.get("at")}
        bind_windows(rows, self.windows)
        by_id = {w["segment"]: w for w in self.windows}
        result = list(self.original)
        supplied = {}
        for i, row in enumerate(rows):
            if not isinstance(row, dict) or not isinstance(row.get("segment"), str):
                if partial:
                    continue
                raise ValueError("音乐对位缺少明确的拍摄段")
            sid = row["segment"]
            if sid in self.targets or sid not in by_id:
                supplied.setdefault(sid, []).append((row, i in omitted))
        for sid, window in by_id.items():
            indices = [i for i, r in enumerate(self.original) if r["segment"] == sid]
            pending = [i for i in indices if i in self.pending]
            candidates = supplied.pop(sid, [])
            if not pending:
                # A wholly missing segment can legitimately have more than one new cue.
                result.extend(row for row, _ in candidates)
                continue
            good = [self.original[i] for i in indices if i not in self.pending]
            frozen = {self.clock(r, window) for r in good}
            pool = [(row, blank, self.clock(row, window)) for row, blank in candidates if row not in good]
            # Resolve recoverable time points before assigning a row whose time was itself wrong.
            anchors = {i: self.clock(self.original[i], window) for i in pending}
            remaining = Counter(anchors.values())
            for i in sorted(pending, key=lambda k: anchors[k] is None):
                at = anchors[i]
                if at is not None:
                    matches = [j for j, (_, blank, point) in enumerate(pool) if not blank and point == at]
                else:
                    matches = [j for j, (_, blank, point) in enumerate(pool) if not blank and point not in frozen]
                if not matches and len(pending) == 1:
                    matches = [j for j, (_, blank, _) in enumerate(pool) if blank]
                if not matches or len(matches) > remaining[at]:
                    if partial:
                        continue
                    raise ValueError(f"{sid} 仍缺少能唯一对应原行的音乐对位")
                row, _, _ = pool.pop(matches[0])
                remaining[at] -= 1
                result[i] = dict(row, at=self.original[i]["at"]) if at is not None else row
        # Keep unknown targets visible to the ordinary schema and coverage checks.
        result.extend(r for group in supplied.values() for r, _ in group)
        order = {sid: i for i, sid in enumerate(by_id)}
        return sorted(result, key=lambda row: order.get(row["segment"], len(order)))


def _partition_cues(value, schema, cfg, mode):
    windows = cfg["_segmentWindows"]
    rows = deepcopy(value) if isinstance(value, list) else []
    bind_windows(rows, windows)
    by_id = {w["segment"]: w for w in windows}
    retained, original, invalid, errors = [], [], set(), []
    validator = Draft202012Validator(schema["items"])
    for index, row in enumerate(rows, 1):
        sid = row.get("segment") if isinstance(row, dict) else None
        known = isinstance(sid, str) and sid in by_id
        if known:
            original.append(row)
        try:
            if not known or not validator.is_valid(row):
                raise ValueError("音乐对位条目不完整或段号不在本次依据中")
            publishing.cue_rows([row], "enabled", [by_id[sid]], False)
        except (Rejected, ValueError):
            errors.append(f"cues.{sid} 第 {index} 行" if known else f"cues 第 {index} 行")
            if known:
                invalid.add(len(original)-1)
        else:
            retained.append(row)
    required = cfg.get("copy_format") == "instrumental_v1" and mode != "backup"
    covered = {row["segment"] for row in retained}
    targets = {original[i]['segment'] for i in invalid}
    if required:
        targets.update(by_id.keys() - covered)
    if not isinstance(value, list):
        return None, schema, ["cues", *(f"cues.{sid}" for sid in by_id if sid in targets)]
    if errors or targets:
        paths = [*errors, *(f"cues.{sid}" for sid in by_id if sid in targets)]
        return CueRepair(original, windows, targets, invalid), schema, list(dict.fromkeys(paths))
    return retained, None, []


def partition(value,schema,cfg,path=''):
    """Build the exact correction schema and keep only validated leaves."""
    if schema.get('type')!='object':
        ok=Draft202012Validator(schema).is_valid(value)
        if isinstance(value,str):
            if path.endswith('.description') or path.endswith('youtube.title'):
                ok=ok and bool(value.strip())
            if cfg.get('platform')=='tiktok_shop' and OFFSITE.search(value):
                ok=False
            if cfg.get("copy_format") == "instrumental_v1" and path == "suno_exclude":
                ok = ok and bool(re.search(r"\bvocals\b", value, re.I))
            if path == "platforms.youtube.title":
                ok = ok and bool(publishing.sanitize_youtube_text(value))
            if path == "platforms.youtube.description":
                try:
                    publishing.youtube_description(value, cfg.get("_aspectRatio"), cfg.get("_chapters"),
                                                   cfg.get("_segmentWindows"))
                except Rejected:
                    ok = False
            if path == "platforms.instagram.description":
                ok = ok and len(re.findall(r"(?<![\w@])@[\w.]+", value)) <= 20
        return (value,None,[]) if ok else (None,schema,[path])
    good,missing,paths={},{},[]
    for key,sub in schema['properties'].items():
        child=value.get(key) if isinstance(value,dict) else None
        if not path and key == "cues" and cfg.get("_segmentWindows"):
            valid,required,errors=_partition_cues(child,sub,cfg,value.get("music") if isinstance(value,dict) else None)
        else:
            valid,required,errors=partition(child,sub,cfg,(path+'.'+key).strip('.'))
        if valid is not None and valid!={}:
            good[key]=valid
        if required:
            missing[key]=required
            paths.extend(errors)
    remaining=dict(schema,properties=missing,required=list(missing)) if missing else None
    return good,remaining,paths


def merge(kept,correction, *, partial=False):
    if not isinstance(correction,dict):
        if not kept:
            return correction
        correction = {}
    result=dict(correction)
    for key,value in kept.items():
        if isinstance(value, CueRepair):
            result[key] = value.apply(correction.get(key), partial=partial)
        elif isinstance(value,dict):
            result[key]=merge(value,correction.get(key,{}), partial=partial)
        else:
            result[key]=value
    return result


def draft_config(cfg, basis):
    return dict(cfg, _aspectRatio=str(basis.get("aspectRatio") or "9:16").strip() or "9:16",
                _chapters=publishing.chapters_from_basis(basis), _segmentWindows=basis.get("segments", []))


def draft_fields(raw, kept, schema, cfg):
    from .publishreview import score_fields
    value = read(raw)
    if isinstance(value, dict):
        value = score_fields(value, schema['properties'])
    return publishing.unified_draft_fields(
        merge(kept, value), schema, cfg, aspect_ratio=cfg["_aspectRatio"], chapters=cfg["_chapters"])


def response(directory, run, number):
    """Validate a bound receipt before using it as either the base or the correction."""
    data = (directory / f"raw-response-{number}.txt").read_bytes()
    marker = directory / "work" / f"intake-{number}.json"
    if marker.is_file():
        saved = json.loads(marker.read_bytes())
        if (saved.get("runId"), saved.get("purpose"), saved.get("digest")) != (
                run["id"], run["purpose"], sha256_bytes(data)):
            raise ValueError("发布稿原回复与本次回执不符")
    return data.decode()


def _unique_fields(pairs):
    """Duplicate fields cannot be used, but other unambiguous fields are still original work."""
    values, repeated = {}, set()
    for key, value in pairs:
        if key in values:
            repeated.add(key)
        values[key] = value
    return {key: value for key, value in values.items() if key not in repeated}


def prepare(raw, schema, cfg):
    """Only recover unambiguous leaves from the original, never accept a duplicate as a fix."""
    from .publishreview import score_fields
    try:
        text = unbox(raw) if isinstance(raw, str) else ""
        value = json.loads(text, object_pairs_hook=_unique_fields) if text.startswith("{") else read(raw)
        if isinstance(value, dict):
            value = score_fields(value, schema['properties'])
        return partition(value, schema, cfg)
    except ValueError:
        return {}, None, []


def combined_source(raw, kept, schema):
    """Rejoin only validated leaves. Keep the original if the next reply cannot be decoded."""
    from .publishreview import score_fields
    if not kept:
        return raw
    try:
        patch = read(raw)
        if isinstance(patch, dict):
            patch = score_fields(patch, schema['properties'])
    except ValueError:
        patch = {}
    return json.dumps(merge(kept, patch, partial=True), ensure_ascii=False)


def before_attempt(directory, run, schema, cfg, source=None):
    """Reconstruct the exact approved partial manuscript immediately before the last dispatch."""
    kept = prepare(source, schema, cfg)[0] if source else {}
    for attempt in range(1, int(run["format_attempts"]) + 1):
        source = combined_source(response(directory, run, attempt), kept, schema)
        kept = prepare(source, schema, cfg)[0]
    return kept


def retry_source(entries, directory, run, latest):
    """Carry accepted leaves through a model switch, including a partial second reply."""
    from .formatrepair import extract_repair_source
    from .publishreview import score_fields
    inputs = {e['role']: e['text'] for e in entries if e['role'] in ('publish_settings', 'publish_basis')}
    if len(inputs) != 2:
        return latest
    cfg = draft_config(publishing.settings(json.loads(inputs['publish_settings'])), json.loads(inputs['publish_basis']))
    schema = publishing.unified_draft_schema(cfg)
    source, _ = extract_repair_source(entries)
    for attempt in range(1, 2 + int(run['format_attempts'])):
        if not (directory / f'raw-response-{attempt}.txt').is_file():
            continue
        raw = response(directory, run, attempt)
        kept = prepare(source, schema, cfg)[0] if source else {}
        if not kept:
            source = raw
            continue
        try:
            patch = read(raw)
            if isinstance(patch, dict):
                patch = score_fields(patch, schema['properties'])
        except ValueError:
            continue
        source = json.dumps(merge(kept, patch, partial=True), ensure_ascii=False)
    return source or latest


def correction_request(request, raw, problems, schema, cfg):
    kept, remaining, missing = prepare(raw, schema, cfg)
    if kept and remaining:
        request.schema = remaining
        request.prompt = request.prompt.rsplit("===== 本次回复要求 =====", 1)[0] + (
            "===== 本次回复要求 =====\n只补以下栏目或拍摄段，其他已通过的内容由工作台保留。\n"
            + ("同段有多行音乐对位时，只交待补正行，原时间点有效时须保留。\n" if "cues" in remaining["properties"] else "")
            + json.dumps(missing, ensure_ascii=False) + "\n原稿供对照：\n" + raw
            + "\n校验问题：" + json.dumps(problems, ensure_ascii=False))
    return kept, bool(kept and remaining)
