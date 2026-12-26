"""Per-stage content rules: writable fields, normalisation of model strings, hard checks, rendering."""
import json
import re

from . import timeline, readable, rhythm, acting, shotrefs
from .storycheck import STORY_FIELDS, check_story, render_story
from . import workflow, supplements

DOCUMENT_STAGES = {"characters", "world", "treatment", "script", "asset_design", "acting", "plan", "prompts", "publish"}

WRITABLE = {
    **workflow.FIELDS,
    "story": (*STORY_FIELDS, "adaptation"),
    "script": ("scenes", "notes"),
    "plan": ("shots", "segments", "notes", "rhythmTable"),
    "prompts": ("segments", "notes"),
    "publish": ("title", "body", "tags", "platforms", "suno_style", "suno_exclude", "music", "cues", "extraFields"),
}
WRITABLE.update({s: (*WRITABLE[s], "decisionNotes") for s in workflow.ORDER if "decisionNotes" not in WRITABLE[s]})
WRITABLE.update({s: (*WRITABLE[s], "supplements") for s in supplements.STAGES})
WRITABLE["script"] += ("breakdown", "shootingSegments")
JSON_FIELDS = {(s,"supplements") for s in supplements.STAGES} | {("script","breakdown"), ("script","shootingSegments")} | {(s,"decisionNotes") for s in workflow.ORDER} | {("script", "scenes"), ("plan", "shots"), ("plan", "segments"), ("prompts", "segments"),
               ("story", "adaptation"), ("publish", "tags"), ("publish", "platforms"), ("publish","extraFields"), ("publish", "cues")} | workflow.JSON_FIELDS
NEXT = workflow.NEXT
TIME_RE = re.compile(r"(\d{2}):(\d{2})(?:\.(\d{3}))?\s*[-–—~]\s*(\d{2}):(\d{2})(?:\.(\d{3}))?")
LABEL_RE = re.compile(r"(?:图片|视频|音频)\d+")
KIND_LABEL = {"image": "图片", "video": "视频", "audio": "音频"}


for _stage in ("asset_design","acting","plan","prompts"):
    WRITABLE[_stage] += ("productionNoteResponses",)
    JSON_FIELDS.add((_stage,"productionNoteResponses"))

def normalize(stage, field, value):
    if field == "notes" and isinstance(value,list) and all(isinstance(s,str) for s in value):
        return "\n".join(value)
    if field == "notes" and isinstance(value,str) and value.lstrip().startswith("["):
        try:
            parts = json.loads(value)
        except ValueError:
            pass
        else:
            if isinstance(parts,list) and all(isinstance(s,str) for s in parts):
                return "\n".join(parts)
    if (stage, field) in JSON_FIELDS and isinstance(value, str):
        try:
            fenced = re.fullmatch(r"\s*```(?:json)?\s*([\[{].*[\]}])\s*```\s*", value, re.S|re.I)
            if stage == "publish":
                from .intake import unique_pairs
                value = json.loads(fenced[1] if fenced else value, object_pairs_hook=unique_pairs)
            else:
                value = json.loads(fenced[1] if fenced else value)
        except ValueError:
            if field in ("decisionNotes", "productionNoteResponses"):
                return []
            if (stage, field) == ("script", "scenes"):
                return [dict(id="全文", action=value)]
            raise
    if field in ("decisionNotes", "productionNoteResponses"):
        return [r for r in value if isinstance(r,dict)] if isinstance(value,list) else []
    boolean_fields = {('characters','characters'): 'identityRequired',
                      ('asset_design','assets'): 'keyVisual', ('stress','options'): 'changesCore'}
    key = boolean_fields.get((stage,field))
    if key and isinstance(value,list):
        for item in value:
            if isinstance(item,dict) and isinstance(item.get(key),str):
                literal = item[key].strip().lower()
                if literal in ('true','false'):
                    item[key] = literal == 'true'
    if (stage, field) == ('script', 'shootingSegments') and isinstance(value, list):
        from . import shooting
        for item in value:
            if isinstance(item, dict) and 'duration_ms' not in item:
                dur = shooting.segment_duration_ms(item)
                if type(dur) is int:
                    item['duration_ms'] = dur
    return value


def readable_field_errors(stage, parsed):
    """Check only supplied, independently readable values. No adoption or inferred omissions."""
    if stage == "stress":
        from . import structure
        from copy import deepcopy
        report = deepcopy(parsed)
        report.setdefault("productionNotes", [])
        structure.normalize_draft(stage, report, {}, {})
        problems = workflow.report_item_errors(report, parsed.get("issues"))
        problems.extend(f"{key} 须为 JSON 数组，无问题时填 []" for key in ("issues", "options")
                        if key in parsed and not isinstance(parsed[key], list))
        return problems
    if stage == "script":
        from .shooting import writing_problems
        return ((check_content(stage, parsed) if "scenes" in parsed else [])
                + (writing_problems(stage, parsed) if "shootingSegments" in parsed else []))
    if stage == "asset_design" and "assets" in parsed:
        return workflow.check(stage, dict({"strategy": "lightweight"}, **parsed))
    field = {"characters": "characters", "world": "rules", "treatment": "scenes", "story": "synopsis"}.get(stage)
    return check_content(stage, parsed) if field in parsed else []


def to_ms(m, s, ms):
    return (int(m) * 60 + int(s)) * 1000 + int(ms or 0)


def time_gaps(txt: str, duration_ms: int) -> list[list[int]]:
    """Ranges of the segment not covered by any time sentence (e.g. a 13 s segment written to 9 s)."""
    spans = sorted((to_ms(*m.groups()[:3]), to_ms(*m.groups()[3:])) for m in TIME_RE.finditer(txt))
    gaps, cursor = [], 0
    for a, b in spans:
        if a > cursor:
            gaps.append([cursor, a])
        cursor = max(cursor, b)
    if cursor < duration_ms:
        gaps.append([cursor, duration_ms])
    return gaps


def expected_labels(refs: list[dict]) -> list[str]:
    counts, out = {}, []
    for ref in refs:
        counts[ref["kind"]] = counts.get(ref["kind"], 0) + 1
        out.append(KIND_LABEL[ref["kind"]] + str(counts[ref["kind"]]))
    return out


def check_segment_prompt(seg_id: str, entry: dict, duration_ms: int, strategy: str, shot_ids=(), *, windows=None, profile=None, checks=None) -> list[dict]:
    problems = []
    if not isinstance(entry, dict):
        return [dict(segment=seg_id, problem="本段提示词须为对象")]
    refs = entry.get("refs", [])
    txt = entry.get("txt", "")
    refs_known = isinstance(refs, list)
    if not refs_known:
        problems.append(dict(segment=seg_id, problem="refs 须为含有效素材类型的数组"))
        refs = []
    for n, ref in enumerate(refs, 1):
        if not isinstance(ref, dict) or not isinstance(ref.get("kind"), str) or ref["kind"] not in KIND_LABEL:
            problems.append(dict(segment=seg_id, problem=f"refs 第 {n} 项须为含有效素材类型的对象"))
            refs_known = False
            if not isinstance(ref, dict):
                continue
        if isinstance(ref.get("assetVersionId"), (dict, list)):
            problems.append(dict(segment=seg_id, problem=f"refs 第 {n} 项的素材版本编号无效"))
            refs_known = False
        if "shots" in ref:
            shots = ref["shots"]
            if (not isinstance(shots, list) or not shots or any(not isinstance(s, str) or s not in shot_ids for s in shots)
                    or len(set(shots)) != len(shots)):
                problems.append(dict(segment=seg_id, problem=f"参考第 {n} 项的作用镜头须为本段实际镜号且不得重复"))
    if not isinstance(entry.get("sound", {}), dict):
        problems.append(dict(segment=seg_id, problem="sound 须为声音对象，包含 bgm、ambience、dialogue"))
    text_known = isinstance(txt, str)
    if not text_known:
        problems.append(dict(segment=seg_id, problem="TXT 须为文本"))
    elif not txt.strip():
        problems.append(dict(segment=seg_id, problem="TXT 为空"))
    if entry.get("assembly") and refs_known and text_known:
        from .roleassembly import check
        try:
            check(entry)
        except (ValueError, KeyError, TypeError) as exc:
            problems.append(dict(segment=seg_id, problem=f"角色定稿与实际绑定不符：{exc}"))
    if refs_known and [r.get("label") for r in refs] != expected_labels(refs):
        problems.append(dict(segment=seg_id, problem="参考标签与上传顺序不符"))
    labels_known = refs_known and all(isinstance(r.get("label"), str) for r in refs)
    happy = entry.get("prompt_format") == "happywan"
    profile = profile or {}
    if profile and (profile.get("format") == "happywan") != happy:
        problems.append(dict(segment=seg_id, problem="正文格式与本集选择的方案不符"))
    if not happy and text_known and labels_known:
        labels = {r["label"] for r in refs}
        mentioned = set(LABEL_RE.findall(txt))
        if entry.get("prompt_format") == "h3_official":
            from .officialh3 import package_text
            mentioned.update(LABEL_RE.findall(package_text(txt)))
        for label in sorted(mentioned - labels):
            problems.append(dict(segment=seg_id, problem=f"正文引用了不存在的参考 {label}"))
    counts = {k: sum(1 for r in refs if isinstance(r, dict) and r.get("kind") == k) for k in KIND_LABEL}
    if profile or happy:
        from .videochannels import H3, FAL
        from .officialh3 import package_text
        cap = FAL if happy else H3
        for key, actual, name in (("maxImages",counts["image"],"图片"), ("maxVideos",counts["video"],"视频"),
                                  ("maxAudios",counts["audio"],"音频"), ("maxTotal",len(refs),"参考合计"),
                                  ("maxSeconds",duration_ms/1000,"秒数")):
            if not refs_known and key != "maxSeconds":
                continue
            limit = min(cap[key], profile.get(key,cap[key]))
            if actual > limit:
                problems.append(dict(segment=seg_id,problem=f"{name}需要 {actual:g}，上限 {limit}"))
        if refs_known and counts["image"] < 1:
            problems.append(dict(segment=seg_id,problem="请提供本段实际参考图"))
        if duration_ms < profile.get("minSeconds",0)*1000:
            problems.append(dict(segment=seg_id,problem="本段低于所选方案最短时长"))
        size = len(txt if happy else package_text(txt)) if text_known else None
        if checks is not None and size and profile.get("maxChars"):
            checks["length"] = size <= profile["maxChars"]
        if size is not None and profile.get("maxChars") and size > profile["maxChars"]:
            problems.append(dict(segment=seg_id,problem=f"正文含引用共 {size} 字符，超过上限 {profile['maxChars']}，精简重复描述，保留原话、时序及引用"))
    elif refs_known and (not 1 <= counts["image"] <= 9 or len(refs) > 12 or counts["video"] > 1 or counts["audio"] > 3):
        problems.append(dict(segment=seg_id, problem="参考数量超出限制（1–12 项，图片1–9、视频≤1、音频≤3）"))
    if refs_known and strategy == "grid" and (len(refs) != 1 or not refs[0].get("grid")):
        problems.append(dict(segment=seg_id, problem="grid 段的交付输入只能是本段一张九宫格"))
    if refs_known and len({r.get("assetVersionId") for r in refs}) != len(refs):
        problems.append(dict(segment=seg_id, problem="同段参考重复"))
    if not text_known:
        return problems
    if happy:
        from .videoformats import happywan_problems
        shared_cuts = {}
        issues = happywan_problems(txt, refs if labels_known else None, duration_ms, windows, shared_cuts=shared_cuts, checks=checks)
        for n, issue in enumerate(issues):
            finding = dict(segment=seg_id, problem=issue)
            if n in shared_cuts:
                finding["sharedCut"] = shared_cuts[n]
            problems.append(finding)
        return problems
    if entry.get("prompt_format") in ("h3_official", "readable_v3"):
        from .h3rework import shot_ranges, shot_window_mapping
        from .officialh3 import package_text
        official = entry["prompt_format"] == "h3_official"
        packed = package_text(txt) if official else txt
        if official and not packed.startswith("subject_definitions:"):
            problems.append(dict(segment=seg_id, problem="本段官方提示词缺少开头 subject_definitions:"))
        if checks is not None and official:
            checks["subject_definitions"] = packed.startswith("subject_definitions:")
        try:
            if windows is None:
                shot_ranges(packed)
            else:
                shot_window_mapping(packed, windows)
            if checks is not None:
                checks["windows"] = True
        except ValueError as exc:
            if checks is not None:
                checks["windows"] = False
            problems.append(dict(segment=seg_id, problem=str(exc)))
    if entry.get("prompt_format") == "readable_v3":
        try:
            readable.validate(entry, strategy, duration_ms)
        except (TypeError, ValueError) as exc:
            problems.append(dict(segment=seg_id, problem=str(exc)))
    if entry.get("prompt_format") == "h3_official":
        return problems
    for a, b in time_gaps(txt, duration_ms):
        problems.append(dict(segment=seg_id, problem=f"时间句缺少 {a / 1000:g}–{b / 1000:g} 秒"))
    return problems


def check_content(stage: str, content: dict, plan: dict | None = None) -> list[str]:
    if stage in workflow.FIELDS:
        return workflow.check(stage, content)
    if stage == "story":
        value = content.get("synopsis")
        errors = [] if isinstance(value, str) and value.strip() else ["故事梗概须有实际内容"]
        for field in ("cast", "handoff", "notes", "spine", "timeline", "props", "causes"):
            if field in content and not isinstance(content[field], str):
                errors.append(f"{field} 须为文本")
        return errors
    if stage == "script":
        scenes = content.get("scenes") or []
        if not isinstance(scenes, list) or not scenes:
            return ["分场剧本须有实际内容"]
        errors, seen = [], {}
        for n, scene in enumerate(scenes, 1):
            if not isinstance(scene, dict):
                errors.append(f"第 {n} 场不是有效记录，分场剧本须有实际内容")
                continue
            sid = scene.get("id")
            if not isinstance(sid, str) or not sid.strip():
                errors.append(f"第 {n} 场缺少场号，剧情阶段须有唯一场号供镜头追溯")
            elif sid in seen:
                errors.append(f"第 {n} 场与第 {seen[sid]} 场重号 {sid}，剧情阶段须有唯一场号供镜头追溯")
            else:
                seen[sid] = n
            if not isinstance(scene.get("action"), str) or not scene["action"].strip():
                errors.append(f"第 {n} 场缺少 action 动作，分场剧本须有实际内容")
        return errors
    if stage == "plan":
        if not content.get("shots") or not content.get("segments"):
            return ["制作方案须有镜头和生成段"]
        # Drafts can be saved before splitting. The adoption gate applies the episode duration limit.
        if content.get("rhythmTable") or shotrefs.plan_enabled(content):
            try:
                rhythm.check_alignment(rhythm.plan_rows(content), rhythm.plan_table(content))
                if shotrefs.plan_enabled(content):
                    shotrefs.board_rows(content)
            except (ValueError, KeyError, TypeError) as exc:
                return [str(exc)]
        problems = [p["problem"] if not p["segment"] else f"{p['segment']}：{p['problem']}" for p in timeline.check(content)
                    if "超过 15 秒" not in p["problem"]]
        if not problems and any("dialogueCues" in shot for shot in content["shots"]):
            problems.extend(acting.report(content)["errors"])
        return problems
    if stage == "prompts":
        if not plan:
            return ["没有已采用的制作方案"]
        lay = {s["id"]: s for s in timeline.layout(plan)["segments"]}
        errors = []
        if "notes" in content and not isinstance(content["notes"],str):errors.append("notes 须为文本")
        for seg_id, seg in lay.items():
            entry = (content.get("segments") or {}).get(seg_id)
            if not entry:
                errors.append(f"{seg_id}：缺少提示词")
                continue
            errors += [f"{p['segment']}：{p['problem']}" for p in check_segment_prompt(seg_id, entry, seg["duration_ms"],
                                                                                       seg["strategy"], seg["shots"], profile=plan.get("videoProfile"), windows=[s for s in plan["shots"] if s["segment"] == seg_id])]
        if not errors:
            try:
                rhythm.check(plan,content["segments"])
            except (KeyError,ValueError,TypeError) as exc:
                errors.append(str(exc))
        return errors
    if stage == "publish":
        errors = []
        plats = content.get("platforms")
        if isinstance(plats, dict) and plats:
            for pk in ("youtube", "facebook", "instagram", "tiktok"):
                item = plats.get(pk)
                if not isinstance(item, dict) or not isinstance(item.get("description"), str) or not item["description"].strip():
                    errors.append(f"{pk} 平台描述不能为空")
            yt = plats.get("youtube") if isinstance(plats.get("youtube"), dict) else {}
            if not isinstance(yt.get("title"), str) or not yt["title"].strip():
                errors.append("YouTube 标题不能为空")
        else:
            errors.extend(f"{label}不能为空" for key,label in (("title","发布标题"),("body","正文")) if not isinstance(content.get(key),str) or not content[key].strip())
        if not isinstance(content.get("tags",[]),list) or not all(isinstance(t,str) and t.strip() for t in content.get("tags",[])):
            errors.append("话题标签须为文本数组")
        cues = content.get("cues",[])
        if not isinstance(cues,list) or not all(isinstance(c,dict) and isinstance(c.get("at"),str) and isinstance(c.get("action"),str) for c in cues):
            errors.append("音乐对位须逐项填写时间和动作")
        return errors
    return []


def render(stage: str, content: dict) -> str:
    content = {k:v for k,v in content.items() if k != "decisionNotes"}
    if stage == "story":
        return render_story(content)
    if stage == "script":
        labels = {"performance": "关键表演", "choice": "选择与办法", "response": "阻碍与回应",
                  "change": "新局面", "payoff": "预期与回收", "dialogue": "对白", "sound": "声音",
                  "proposedSegments": "拟生成段", "watchPurpose": "观看作用与保留过程", "omit": "可省略的操作",
                  "budgetNote": "时长初估与依据"}
        sections = []
        for scene in content.get("scenes", []):
            lines = [f"## {scene.get('id')} {scene.get('heading', '')}", scene.get("action", "")]
            lines.extend(f"{label}：{scene[key]}" for key, label in labels.items() if scene.get(key))
            sections.append("\n".join(lines))
        if content.get("shootingSegments"):
            sections.append("## 拍摄段落（分镜沿用段号与预算）\n" + json.dumps(content["shootingSegments"], ensure_ascii=False, indent=2))
        if content.get("notes"):
            sections.append(content["notes"])
        return "\n\n".join(sections)
    return json.dumps(content, ensure_ascii=False, indent=2)


def locked_script_errors(original: str, scenes: list[dict]) -> tuple[list[str], str]:
    """Match scene spans monotonically in the original, retaining original offsets."""
    positions = [i for i,char in enumerate(original) if not char.isspace()]
    text = "".join(original[i] for i in positions)
    compact = lambda s: "".join(s.split())
    cursor, end = 0, 0
    problems, omitted = [], []
    if not isinstance(scenes,list) or not scenes:
        return ["定稿缺少场次"], original
    for number, scene in enumerate(scenes,1):
        if not isinstance(scene,dict):
            problems.append(f"第 {number} 场格式无效")
            continue
        sid = scene.get("id") or str(number)
        for key in scene.keys()-{"id","heading","action","dialogue","sound"}:
            if scene[key]:
                problems.append("定稿导入的场次不得包含模型补写字段："+key)
        action=scene.get("action")
        if not isinstance(action,str) or not compact(action):
            problems.append(f"{sid} 缺少正文")
            continue
        for part in (scene.get("heading",""), action):
            if not isinstance(part,str):
                problems.append(f"{sid} 的正文不是导入原文的逐字片段")
                continue
            match=compact(part)
            if not match:
                continue
            start=text.find(match,cursor)
            if start < 0:
                problems.append(f"{sid} 的正文不是导入原文的逐字片段")
                continue
            omitted.append(original[end:positions[start]])
            cursor=start+len(match)
            end=positions[cursor-1]+1
        for key in ("dialogue","sound"):
            field=scene.get(key,"")
            lines=field.splitlines() if isinstance(field,str) else field
            if not isinstance(lines,list) or any(not isinstance(s,str) or compact(s) not in compact(action) for s in lines):
                problems.append(f"{sid} 的{key}不是本场原文")
    omitted.append(original[end:])
    return problems, "".join(omitted)
