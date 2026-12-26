"""Write each video segment in its own request and checkpoint validated replies."""
import json
import re
from collections import deque
from dataclasses import replace
from pathlib import Path

from . import contracts, corrections, formatrepair, generationids, prompts, shotrefs, segmentintake, intake, roleassembly, outputtemplates
from .decisions import valid_notes
from .db import connect, dumps, transaction
from .errors import Conflict, Rejected
from .executors.base import ExecOutcome, ExecRequest
from .filmroles import SelectionChanged
from .officialh3 import has_unquoted_chinese
from .parallelunits import ordered_pair_map, pause_requested, requeue_paused
from .promptassembly import assemble_revision
from .replyformat import bind_writing_reply, document_to_internal, scoped_changes
from .stages import WRITABLE, check_segment_prompt, normalize, render
from .storage import canonical, sha256_bytes, write_atomic

PROMPT_INPUT_ERROR = "分段提示词输入校验失败"
PROMPT_REPEAT_ERROR = "09 原段补正后仍未通过，已保留已完成段"
_HAPPY_PROJECT_PREFIX = "保留项目固定角色外观、同框比例、画面、动作、声音与原文要求。只替换旧分栏和语言格式，按本集 HappyWan 模板组织英文正文。\n"


def scope_outline(plan):
    """Small shot index for locating a change without sending the episode manuscript."""
    result = {s["id"]: [] for s in plan.get("segments", [])}
    for shot in plan.get("shots", []):
        result.setdefault(shot["segment"], []).append({
            "id": shot["id"], "action": str(shot.get("action") or "")[:160],
            **({"sourceSegment":shot["sourceSegment"]} if shot.get("sourceSegment") else {}),
        })
    return result


def _writer_base(entry):
    """Only the actual accepted text states the action after a manual or local edit."""
    if not isinstance(entry, dict) or not entry.get("txt"):
        return entry
    return {k:v for k,v in entry.items() if k not in {"draft","lockedHeader","beforeMute","restoredDigest"}}


_AUTO_SUFFIX = "。只返回当前请求指定段的完整内容。保留未变化窗口文字。"


def revision_scope(wb, db, run, manifest, entries):
    """Restore the scope from the same base and directive for writing, retry and local intake."""
    result = dict(manifest)
    directive = result.get("promptDirective",result.get("promptInstruction") or
                           (result.get("stageDialogue") or {}).get("request",""))
    plan = next((json.loads(e["text"]) for e in entries if e["role"]=="plan_layout"),{})
    selected = set(result.get("promptSegments",[]))
    if "promptOrigin" not in result and selected and directive.endswith(_AUTO_SUFFIX):
        # Pre-upgrade automatic commands can be proved by their original creation receipt.
        receipt = db.execute("""SELECT 1 FROM command c JOIN continuous_run r
              ON c.command_id LIKE r.id||':local:%' OR c.command_id LIKE r.id||':prompt-repair:%'
              WHERE c.kind='create_task' AND json_extract(c.result,'$.taskId')=?""",(run["task_id"],)).fetchone()
        if receipt:
            result["promptOrigin"] = "system"
    if result.get("promptOrigin") == "system":
        return result
    frozen = generationids.for_version(wb,db,run["base_version_id"])
    groups = generationids.rows(frozen)
    if groups or generationids.index(plan):
        if (not groups or plan.get("generationMap") != frozen["generationMap"]) and not result.get("promptNotesOnly"):
            raise ValueError("本版分组与当前分镜不符，请核对所选版本")
    if result.get("promptOrigin")=="feedback":
        named,excluded = result["namedSources"],result["excludedSources"]
    else:
        named,excluded = generationids.revision_targets(directive,groups)
        if not groups:
            from .planwriting import revision_locations
            board = dict(segments=plan.get("layout", {}).get("segments", []), shots=plan.get("shots", []))
            explicit, protected, _ = revision_locations(board, directive)
            named = [dict(segment=sid) for sid in explicit]
            excluded = [dict(segment=sid) for sid in sorted(protected)]
    target = {item["segment"] for item in named}
    blocked = {item["segment"] for item in excluded if "source" not in item}
    if selected and target and selected!=target or (selected | target) & blocked:
        raise ValueError("点名的生成段与当前选择不符")
    result.update(namedSources=named,excludedSources=excluded)
    located = (wb.store.run_dir(run["id"])/"prompt-scope.json").is_file()
    if result.get("promptDialogueFirst") and not (located or result.get("segmentRepair") or result.get("_savedUnit")):
        result.pop("promptSegments",None)
        result["promptAllowed"] = sorted(selected or target)
    elif target:
        result["promptSegments"] = sorted(target)
    return result


def submitted_scope(wb, db, run, manifest, plan, base, segments):
    """The locator or frozen task owns the write scope. A complete response cannot enlarge it."""
    scope = manifest.get("promptSegments")
    located = wb.store.run_dir(run["id"]) / "prompt-scope.json"
    if located.is_file():
        chosen = json.loads(located.read_bytes())
        if scope and set(scope) != set(chosen):
            raise ValueError("留存定位与原任务点名段不一致")
        manifest = dict(manifest, promptSegments=chosen)
    if manifest.get("promptRevisionIndex") or manifest.get("promptOrigin") or manifest.get("promptSegments"):
        manifest = revision_scope(wb, db, run, manifest, [dict(role="plan_layout", text=dumps(plan))])
    scope = manifest.get("promptSegments")
    if not scope:
        if manifest.get("promptRevisionIndex") and not manifest.get("legacyPromptReplyRepair"):
            raise ValueError("提示词返修缺少原任务点名段，不能接收整稿改写")
        return {}, segments
    selected = set(scope)
    if not selected <= segments.keys():
        raise ValueError("未收到点名生成段：" + "、".join(sorted(selected - segments.keys())))
    previous = base.get("segments", {})
    for sid, item in segments.items():
        if sid not in selected and (sid not in previous or item != previous[sid]):
            raise ValueError("提示词返修不能改动未点名段：" + sid)
    windows = segmentintake.revision_windows(plan, base, manifest)
    return windows, {sid: item for sid, item in segments.items() if sid in selected}


def note_inputs(base, scope, frozen):
    """Bind a notes-only request to the saved segment, independently of today's storyboard."""
    from .errors import Rejected
    segments = base.get("segments",{})
    if set(scope) - segments.keys():
        raise Rejected("备注指定段不在本次底稿内")
    slots = (frozen.get("layout") or {}).get("segments") or frozen.get("segments",[])
    if not slots:
        slots = [dict(id=sid) for sid in segments]
    if set(scope) - {s["id"] for s in slots}:
        raise Rejected("无法确认原稿备注的分段范围")
    board = dict(layout=dict(segments=slots),shots=frozen.get("shots",[]),
                 **{k:frozen[k] for k in ("generationMap","videoProfile") if k in frozen})
    scaffold = {sid:dict(refs=entry.get("refs",[]),prompt_format=entry.get("prompt_format"))
                for sid,entry in segments.items() if sid in scope}
    return [dict(role="plan_layout",name="layout.json",text=dumps(board)),
            dict(role="prompt_scaffold",name="本段原有参考.json",text=dumps(scaffold))]


def revision_index(entries, base, notes_only, dialogue):
    keep = {"request", "format_repair_source", "director_decisions", "citation", "stage_status",
            "conversation", "production_note_assignments", "repair_scope", "trial_reference"}
    if dialogue:
        keep.update(('method','step_requirements','cooperation'))
    result = [_method_context(e) for e in entries if (e["role"] in keep or (e.get("binary") and e["name"].startswith("附件")))
              and (e["role"], e.get("name")) != ("request", "提示词组装职责") and not _layout_method(e)]
    fields = {"notes": base.get("notes", "")} if notes_only else {k:v for k,v in base.items() if k != "segments"}
    result.append(dict(role="base_version", name="原稿备注与记录", text=dumps(fields)))
    if not notes_only:
        plan = next((json.loads(e["text"]) for e in entries if e["role"] == "plan_layout"), {})
        outline = scope_outline(dict(segments=plan.get("layout", {}).get("segments", []), shots=plan.get("shots", [])))
        groups = generationids.rows(plan)
        if groups:
            result.append(dict(role="generation_order",name="显示序号、实际段与来源窗口",text=dumps(groups)))
        result.append(dict(role="segment_index", name="可定位段与镜头", text=dumps(outline)))
        # An interactive question or cross-stage check can cite the current text
        # of the named shots. Explicit read-only discussions use their normal input.
        if dialogue:
            from .planwriting import mentioned_plan_segments
            material = "\n".join(e["text"] for e in result if e["role"] in ("request","repair_scope"))
            ids = mentioned_plan_segments(dict(segments=plan.get("layout", {}).get("segments", []), shots=plan.get("shots", [])), material)
            if groups:
                ids = {p["segment"] for p in generationids.locate(dialogue["request"],groups)}
            if ids:
                excerpts = {sid:_writer_base(base["segments"][sid]) for sid in ids if sid in base.get("segments", {})}
                result.append(dict(role="selected_segments", name="点名段原文", text=dumps(excerpts)))
    return result


def requested_scope(reply, entries, manifest):
    """A draft with segment IDs dispatches work; all other replies use normal validation."""
    if not isinstance(reply, dict) or reply.get("kind") != "draft":
        return None
    changes = reply.get("changes")
    if not isinstance(changes, list) or any(not isinstance(c, dict) for c in changes):
        raise ValueError("请按本次契约提交修订字段")
    if manifest.get("promptNotesOnly"):
        return None
    if not any(c.get("field") == "segments" for c in changes):
        return None
    changes = scoped_changes(changes, {"segments"})
    if len(changes) != 1 or not isinstance(changes[0].get("value"), str):
        raise ValueError("按索引只提交 segments 段号数组")
    reply = dict(reply, changes=changes)
    dialogue = manifest.get("stageDialogue")
    if dialogue:
        schema = contracts.stage_dialogue_schema(dialogue.get("auto"))
        if not contracts.Draft202012Validator(schema).is_valid(reply) or reply.get("removedIds"):
            raise ValueError("改稿须给出有效段号")
    elif contracts.validate(reply):
        raise ValueError("段号选择回包不符合本次写稿格式")
    scope = json.loads(changes[0]["value"])
    scaffold = next((json.loads(e["text"]) for e in entries if e["role"] == "prompt_scaffold"), {})
    if not isinstance(scope, list) or not scope or any(not isinstance(s,str) or s not in scaffold for s in scope):
        raise ValueError("请从本次索引中选择确实需要修改的段号")
    plan = next((json.loads(e["text"]) for e in entries if e["role"]=="plan_layout"),{})
    allowed = set(manifest.get("promptAllowed",[]))
    blocked = {i["segment"] for i in manifest.get("excludedSources",[]) if "source" not in i}
    if allowed and set(scope)!=allowed or set(scope) & blocked:
        raise ValueError("本次定位超出导演授权的生成段")
    instruction = manifest.get("promptDirective",manifest.get("promptInstruction",""))
    if manifest.get("promptShot"):
        instruction = manifest["promptShot"]
    names = segmentintake.named_shots(plan.get("shots",[]),instruction,single_segment=False)
    if names:
        allowed = {s['segment'] for s in plan["shots"] if s["id"] in names}
        if allowed != set(scope):
            raise ValueError("本次只能处理点名镜头所在段")
    return sorted(set(scope))


def refresh_retry_inputs(wb, db, task, header, entries):
    """Check current project inputs using the original task's reference-image scope."""
    from . import decisions, productionnotes, supplements, workflow
    eid = task["episode_id"]
    wb._require_workflow_inputs(db, eid, "prompts")
    original = dict(task, promptSegments=header.get("promptSegments"), promptBaseId=header.get("baseVersionId"))

    def project_image(entry):
        return entry["role"] == "image" and not Path(entry["name"]).stem.startswith("附件")

    if any(e.get("name") == "原图输入范围" and e["role"] == "stage_contract" for e in entries):
        original["reads_images"] = False
    elif any(project_image(e) for e in entries):
        original["reads_images"] = True
    roles = {"prompt_scaffold", "material_use_conclusions", "plan_layout", "shot_rhythm", "role_states",
             "script_scene_source", "cast_bindings", "episode_assets", "dialogue_timing",
             "required_images", "product_placement"}
    def dynamic(entry):
        return entry["role"] in roles or project_image(entry)
    fresh = [e for e in wb._extra_creation_inputs(db, original) if dynamic(e)]
    roles.update(("director_decisions", "production_notes", "production_supplements", "production_note_assignments"))
    fresh.extend(decisions.decision_entries(db, eid, "prompts"))
    fresh.extend(supplements.entries(db, eid))
    report = productionnotes.model_context(db, eid)
    if report.get("notes"):
        fresh.append(dict(role="production_notes", name="制作提醒.json", text=canonical(report["notes"]).decode()))
    fresh.append(dict(role="production_note_assignments", name="制作提醒来源与分工.json", text=dumps(report)))
    for stage in workflow.DEPENDENCIES["prompts"]:
        role = "adopted_" + stage
        roles.add(role)
        version = db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage=?",
                             (eid, stage)).fetchone()
        if version and version[0]:
            fresh.append(dict(role=role, name=stage + ":" + version[0],
                              text=wb._adopted_stage_text(db, eid, stage)))
    # Preserve the order of methods, director messages and non-project attachments.
    by_role = {}
    for e in fresh:
        by_role.setdefault(e["role"], []).append(e)
    result = []
    for e in entries:
        if dynamic(e):
            result.extend(by_role.pop(e["role"], []))
        else:
            result.append(e)
    for pending in by_role.values():
        result.extend(pending)
    return result


def scoped_entries(entries, sid, segment, layout, *, shots=()):
    refs = [ref["assetVersionId"] for ref in segment["refs"]]
    sources = {}
    for entry in entries:
        if entry["role"] == "script_scene_source":
            for binding in json.loads(entry["text"])["segments"].get(sid, []):
                if binding.get("sceneId"):
                    sources.setdefault(binding["sceneId"], set()).update(binding.get("shots") or [])
    by_shot = {}
    for scene, ids in sources.items():
        for key in ids:
            by_shot.setdefault(key, set()).add(scene)

    def sourced(shot):
        matched = by_shot.get(shot.get("id"), set())
        if len(matched) != 1:
            return shot
        return dict(shot, origin=dict(shot.get("origin") or {}, scene=next(iter(matched))))

    scenes = set(sources) | ({(sourced(s).get("origin") or {}).get("scene") for s in shots} - {None, ""})

    from .productionnotes import scoped_handoff
    handoff = next((scoped_handoff(json.loads(e["text"]), scenes, stage="prompts")
                    for e in entries if e["role"] == "production_note_assignments"), None)

    def applies(item):
        scope = item.get("sceneIds") or item.get("scenes")
        return ((not scope or bool(scenes.intersection(scope)))
                and (not item.get("segments") or sid in item["segments"]))

    images = {}
    result = []
    for e in entries:
        role = e["role"]
        if e.get("binary"):
            images[Path(e["name"]).stem] = e
            continue
        if role.startswith("adopted_") or role in {"required_images", "format_repair_source"}:
            continue
        if role == "project_method" and segment.get("prompt_format") == "happywan":
            # Keep the uploaded edition intact. Only adapt legacy format headings
            # in the writer's copy, preserving the project's character and sound rules.
            text = re.sub(r"(?m)^(#{1,6})[ \t]+(?:官方[ \t]+)?(?:MiniMax[ \t]+)?H3[ \t]*英文稿[ \t]*\r?$",
                          r"\1 项目英文描述要求", e["text"], flags=re.I)
            text = re.sub(r"(?m)^(#{1,6})[ \t]+readable_v3[^\n]*$", r"\1 项目内容参考", text)
            # Preserve the original section boundaries for the event writer. The older
            # normalized text remains the checkpoint input for in-progress episodes.
            e = dict(e, text=_HAPPY_PROJECT_PREFIX+text, projectMethodSource=e["text"])
        if role in {"director_decisions", "production_notes", "production_supplements"}:
            rows = (handoff["notes"] if handoff is not None and role == "production_notes" else
                    [r for r in json.loads(e["text"]) if applies(r)])
            if not rows:
                continue
            e = dict(e, text=dumps(rows))
        elif role == "product_placement":
            rows = [r for r in json.loads(e["text"]) if r.get("segment") == sid]
            if not rows:
                continue
            e = dict(e, text=dumps(rows))
        elif role == "role_states":
            rows = [r for r in json.loads(e["text"]) if r.get("imageId") in refs]
            if not rows:
                continue
            e = dict(e, text=dumps(rows))
        elif role == "production_note_assignments":
            if not handoff["notes"]:
                continue
            e = dict(e, text=dumps(handoff))
        elif role in {"prompt_scaffold", "material_use_conclusions", "plan_layout", "shot_rhythm",
                    "script_scene_source", "cast_bindings", "episode_assets", "dialogue_timing"}:
            data = json.loads(e["text"])
            if role in {"prompt_scaffold", "material_use_conclusions"}:
                data = {sid:data.get(sid)}
            elif role == "plan_layout":
                if data.get("videoProfile") and segment.get("sound",{}).get("dialogue"):
                    result.append(dict(role="stage_contract",name="本段已锁定声音",
                                       text="本段保留已采用对白，开启输出音轨。模板中的静音或禁言要求不能覆盖已锁定的说话人、原话、发声时间和项目声音权限。"))
                data = dict(layout=dict(segments=[layout]), shots=[sourced(s) for s in data["shots"] if s["segment"] == sid])
            elif role == "script_scene_source":
                bindings = data["segments"].get(sid, [])
                data = dict(segments={sid:bindings}, scenes={s["sceneId"]:data["scenes"].get(s["sceneId"]) for s in bindings})
            elif role == "cast_bindings":
                data["rows"] = [r for r in data["rows"] if r["segment"] == sid]
                visible = shotrefs.visible_roles(shots)
                for row in data["rows"]:
                    row["cells"] = shotrefs.synchronized_cast(row["cells"], data.get("roster", {}), visible)
            elif role == "episode_assets":
                data = [a for a in data if a["assetVersionId"] in refs]
            elif role == "shot_rhythm":
                data = [r for r in data if r["段ID"] == sid]
            else:
                data = [r for r in data.get("rows", []) if r["segment"] == sid]
            e = dict(e, text=dumps(data))
        result.append(e)
    return result + [images[vid] for vid in refs if vid in images] + [e for key,e in images.items() if key.startswith("附件")]


def repair_segment_document(raw, sid):
    """Close only the segment map between a complete named entry and document metadata."""
    if not isinstance(raw, str):
        return None
    header = re.match(r'\s*\{\s*"segments"\s*:\s*\{\s*' + re.escape(json.dumps(sid)) + r'\s*:\s*', raw)
    if not header:
        return None

    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("重复字段")
        return result

    decoder = json.JSONDecoder(object_pairs_hook=unique_fields)
    try:
        entry, end = decoder.raw_decode(raw, header.end())
        if not isinstance(entry, dict) or not raw[end:].lstrip().startswith(','):
            return None
        document = decoder.decode((raw[:end] + '}' + raw[end:]).strip())
    except (ValueError, RecursionError):
        return None
    if set(document) - set(WRITABLE['prompts']) or list(document['segments']) != [sid]:
        return None
    return document


def segment_map(value, sid):
    from .structure import segment_entry
    return segment_entry(value, sid)


_DRAFT_ERROR = "本段需提交 draft 对象，英文逐镜事件写在 events，临时变化写在各事件的 changes，不交中英文排版成稿"


def _draft_structure(assembly, music="None", refs=None):
    """The example follows upload order even if subject definitions were reordered."""
    fixed = {role["asset"] for role in assembly["roles"] if not role["grid"]}
    order = [r["assetVersionId"] for r in refs] if refs is not None else assembly["subjects"]
    uses = ["" if aid in fixed else "English purpose of this reference" for aid in order]
    shape = dict(draft=dict(summary="Story and camera in English", uses=uses,
                            events=[dict(action="Action and camera only", changes=[
                                dict(role="exact key from visibleRoles", text="Temporary change in English")])],
                            soundscape="English sound design", music=music))
    if outputtemplates.inline(assembly.get("outputTemplate")):
        shape["draft"]["events"] = [dict(action="Action, camera and any visible change in English")]
        return ("Return only a JSON object. draft must be an object, starting with summary.\n"
                + json.dumps(shape, ensure_ascii=False, separators=(",", ":"))
                + f"\nWrite exactly {len(assembly['windows'])} events, one per window, and {len(uses)} uses in upload order. "
                "Leave the indicated identity slots empty. Describe essential changes within the relevant action only. "
                "Do not repeat unchanged states or fixed traits. Keep each action concise. Preserve dialogue and on-screen "
                "text verbatim. No separate state list, image numbers, shot headers or timecodes.")
    return ("Return ONLY a JSON object of this shape. draft is an OBJECT, never a string. "
            "The first keys must be draft then summary.\n" + json.dumps(shape, ensure_ascii=False, separators=(",", ":"))
            + f"\nRequired array lengths: {len(assembly['windows'])} events, {len(uses)} uses. "
            "Expand the one sample event to one object per window, including continuations. "
            "Replace all sample wording. Leave only the indicated fixed identity slots empty. "
            "Each changes item MUST be an object with role and text. Use [] for no change. "
            "Keep dialogue and on-screen words verbatim. Put temporary appearance in changes, never in action. "
            "Remove redundant descriptions of physique, fur, eyes and clothing from the summary and actions. "
            "Use names for fixed characters. Keep physical actions, expressions, and the original staging. "
            "Do not write a formatted prompt, image numbers, shot headers or timecodes.")


def _event_instructions(assembly, profile, refs=None):
    guide = roleassembly.LEGACY_GUIDE
    if outputtemplates.inline(assembly.get("outputTemplate")):
        guide = roleassembly.GUIDE
        if assembly.get("visualStyle"):
            guide += "\n工作台将逐字加入项目画风，不要在摘要和镜头里抄写画风原文。"
    elif assembly.get("outputTemplate"):
        guide += ("\n同一外观状态沿用完全相同的短句，只写变化部位。不得把拿放道具、走动、台词或机位写进变化。"
                  "同一状态有补充图时沿用同一张。系统会把相同状态的适用时段列在一起。")
        if assembly.get("visualStyle"):
            guide += "\n工作台将逐字加入项目画风，不要在摘要和镜头里抄写画风原文。"
    music = "None"
    if profile.get("nativeMusic") == "on" and profile.get("audio") is not False and profile.get("soundMode") != "off":
        music = "English musical style and arc"
        guide = guide.replace('"music":"None"', '"music":"' + music + '"')
    guide += (f"\n本段按窗口顺序交 {len(assembly['windows'])} 个事件，"
              f"按附件顺序交 {len(assembly['subjects'])} 项用途，固定身份图也用空字符串占位。")
    return guide, _draft_structure(assembly, music, refs)


def ordered_reply(entry, spec):
    """Convert raw attachment-order purposes once. Stored drafts are in subject order."""
    if not spec.get("assembly") or entry.get("assembly") or "draft" not in entry:
        return entry
    subjects = spec["assembly"]["subjects"]
    order = [r["assetVersionId"] for r in spec["refs"]]
    if order == subjects:
        return entry
    draft = entry["draft"]
    if isinstance(draft, str):
        draft = intake.legacy_value(draft)
    uses = draft.get("uses") if isinstance(draft, dict) else None
    if not isinstance(uses,list) or len(uses)!=len(order) or len(set(order))!=len(order) or set(order)!=set(subjects):
        raise ValueError("请按本段实际附件顺序逐项填写素材用途")
    by_id = dict(zip(order,uses))
    return dict(entry, draft=dict(draft, uses=[by_id[aid] for aid in subjects]))


def _draft_repair_source(previous, issue, assembly=None, *, spec=None):
    """Show a misplaced manuscript as source prose, not a JSON reply to imitate."""
    parsed = intake.legacy_value(segmentintake.unbox(previous)) if isinstance(previous, str) else previous
    if outputtemplates.inline((assembly or {}).get("outputTemplate")):
        # A paused run may still have the old generic diagnostic in its receipt.
        # Recheck the retained draft against this segment's frozen inputs only.
        if issue == roleassembly.APPEARANCE_ERROR and spec and isinstance(parsed, dict):
            try:
                roleassembly.render(ordered_reply(parsed, spec), spec)
            except roleassembly.AppearanceError as exc:
                return previous, str(exc)
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        if isinstance(issue, str) and issue.startswith(roleassembly.APPEARANCE_ERROR):
            return previous, issue
        if (issue in (_DRAFT_ERROR, roleassembly.DRAFT_TYPE_ERROR, "须提供本段唯一的英文正文", "本段请分开提交变化和逐镜事件")
                or "changes" in issue):
            issue = "提交 draft 对象。英文逐镜事件写在 events，每个窗口一个 action，必要变化随对应动作写入，不单列状态。"
        return previous, issue
    if isinstance(parsed, dict) and set(parsed) == {"draft"} and isinstance(parsed["draft"], str):
        if not isinstance(intake.legacy_value(parsed["draft"]), dict):
            return parsed["draft"], roleassembly.DRAFT_TYPE_ERROR
    if isinstance(parsed, dict) and isinstance(parsed.get("draft"), dict):
        if problem := roleassembly.event_shape_error(parsed["draft"].get("events", [])):
            return parsed, problem
    if issue in ("须提供本段唯一的英文正文", "本段请分开提交变化和逐镜事件"):
        issue = _DRAFT_ERROR
    return previous, issue


def appearance_plan(previous, issue, spec, sid):
    """Recompute targets from the retained manuscript, never from a writer-supplied range."""
    if not (isinstance(issue, str) and issue.startswith(roleassembly.APPEARANCE_ERROR)
            and outputtemplates.inline((spec.get("assembly") or {}).get("outputTemplate"))):
        return None
    from .appearance_edits import Plan
    source = intake.legacy_value(segmentintake.unbox(previous)) if isinstance(previous, str) else previous
    if isinstance(source,dict) and set(source)=={"result"}:
        source = source["result"]
    if isinstance(source,dict) and set(source)=={"fields"}:
        source = source["fields"]
    if isinstance(source,dict) and "segments" in source:
        source = segment_map(source["segments"], sid)[sid]
    if not isinstance(source,dict) or not isinstance(source.get("draft"),dict):
        raise ValueError("缺少可定位的分段原稿，不能用整稿覆盖")
    try:
        roleassembly.render(ordered_reply(source, spec),spec)
    except roleassembly.AppearanceError as exc:
        return Plan(source,exc.targets,spec)
    raise ValueError("保留稿已无法复现原问题，不派整段重写")


def _event_project_rules(text):
    """Retain director additions even inside an older block-placement section."""
    from .videoformats import creative_text
    lines = []
    for line in text.removeprefix(_HAPPY_PROJECT_PREFIX).splitlines():
        heading = re.match(r"^(#{1,6})\s+(.+)$", line.strip())
        if heading and re.fullmatch(r"readable_v3\s*(?:中文稿的固定段落|声音完整性)|(?:官方\s*)?(?:MiniMax\s*)?H3\s*英文稿",
                                    heading[2], re.I):
            continue
        line = re.sub(r"video_zh及video_zh_version固定角色短块；(?:(?:MILO/LEO)?同框加pair_rules的短块。)?", "", line)
        line = line.replace("详细en用于绘图。", "").replace("固定块本身不写图片序号。", "")
        line = line.replace("visual_style、motion、reference_use、cats_silent、frame_text，grid另用grid_reference。", "")
        line = line.replace("按本段适用项完整引用一次", "落实本段适用的画面与声音要求")
        line = re.sub(r"flex用“实际标签：角色video_zh原文”(?:；同框短块仅一次)?。", "", line)
        line = line.replace("后文直接用角色名，不强制再提图片标签。", "")
        line = line.replace("按现行制作基准落实到英文正文", "遵循现行制作基准")
        line = line.replace("临时服装、湿毛、姿势另写，不改固定块", "临时服装、湿毛和姿势按镜头变化，固定外观不改")
        lines.append(re.sub(r"从视频提示词标准\.json\s*完整引用\s*cats_silent", "按项目发声限制执行", line))
    return creative_text("\n".join(lines))


def _layout_method(entry):
    return entry["role"] == "method" and (
        entry.get("name") in {"happywan.md", "prompts.md", "base-en.txt", "ref-en.txt"}
        or (entry.get("name") == "SKILL.md" and "name: h3-prompt-writing" in entry["text"].splitlines()[:4]))


def _method_context(entry):
    if entry["role"] == "method" and entry.get("name") == "SKILL.md":
        return dict(entry, text=entry["text"].replace(
            "09 按本集选定的视频提示词模板和已定范围写英文成稿，程序继承引用",
            "09 按本集模板和已定范围落实创作要求，程序组装英文成稿并继承引用"))
    return entry


def _assembly_material(entries, profile, *, notes_only=False, targets=()):
    """Adapt the dispatch copy only. Frozen inputs also identify saved segments."""
    from .videoformats import event_contract
    result = []
    for entry in entries:
        role, name = entry["role"], entry.get("name")
        if (role, name) == ("request", "提示词组装职责") or (role == "stage_contract" and name in {
                "本集视频写作要求", "prompts.txt", "制作补充登记要求"}):
            continue
        if (role, name) == ("stage_contract", "制作提醒落实"):
            entry = dict(entry, text=entry["text"].replace("；无法落实的在 notes 说明原因", ""))
        if _layout_method(entry):
            continue
        entry = _method_context(entry)
        if role == "prompt_scaffold" and profile.get("outputTemplate"):
            # The renderer needs these frozen values. Do not invite the writer to fill placeholders.
            specs = json.loads(entry["text"])
            for spec in specs.values():
                contract = (spec or {}).get("assembly", {})
                contract.pop("outputTemplate", None)
                contract.pop("visualStyle", None)
            entry = dict(entry, text=dumps(specs))
        if role == "characterStandard":
            # Bound identities and pair proportions are already in the scoped assembly.
            continue
        if role == "promptStandard":
            blocks = json.loads(entry["text"]).get("blocks", {})
            rules = {key: block.get("en") or block.get("zh") for key, block in blocks.items()
                     if isinstance(block, dict) and (block.get("en") or block.get("zh"))}
            if not rules:
                continue
            entry = dict(role="stage_contract", name="项目画面与声音约束",
                         text="以下为本集画面和声音约束，格图要求只用于九宫格。\n"+dumps(rules))
        elif role == "project_method":
            rules = _event_project_rules(entry.get("projectMethodSource", entry["text"]))
            if not rules:
                continue
            entry = dict(role=role, name=name, text="以下为项目创作约束，固定定义由工作台提供。参考图的表情不锁定全段。\n"+rules)
        result.append(entry)
    if notes_only:
        result.append(dict(role="stage_contract", name="备注修改范围",
                           text="原稿、分镜和制作要求只供核对备注。只修改点名备注，不写正文，不调整镜头、素材或声音。"))
        return result
    result.append(dict(role="stage_contract", name="本集创作与声音要求", text=(
        "沿用本集模板中的创作要求。模板里的排版、编号、范例不作为交稿要求，回复格式只看本次任务。\n"
        + event_contract(profile))))
    result.append(dict(role="stage_contract", name="本段写作分工", text=(
        "按本次范围内采用分镜的窗口顺序、动作因果、拍摄方向、表演、光线和声音节拍写作，保留连续镜头关系和道具状态。"
        "按实际图序继承素材用途与限制，不重选图片。反打用视线传达画外目标，临界动作写清停在哪一步。"
        "交稿前只在本次范围内逐窗口核对动作、方向、对白、画面文字与素材用途，直接修正错漏，不附检查表。")))
    if targets:
        result.append(dict(role="stage_contract", name="本次允许修改的镜头",
                           text=dumps(targets)+"。只按原句定位修改。其他镜头、固定外观、编号、时间、素材和声音保持原样。"))
    else:
        result.append(dict(role="stage_contract", name="组装分工",
                           text="固定外观、同框比例、图号、镜号、时间码和最终英文栏目由工作台组装，不交排版后的成稿。"))
    return result


def local_repair_prompt(prompt, previous, problems, instruction):
    return (prompt + "\n上次回包仅作补正依据。保留指定范围内的有效修改，不扩大修改范围。\n"
            + dumps(dict(previousResponse=previous, errors=problems)) + "\n" + instruction)


def retain_segment_evidence(fields, sid, scaffold, decisions, plan, *, previous=None, original=None):
    """A legacy quotation is optional and must come from this segment."""
    if "decisionNotes" not in fields:
        return
    notes = fields["decisionNotes"]
    rows = [dict(n, segmentId=sid) for n in notes if isinstance(n, dict)
            and n.get("segmentId", sid) == sid] if isinstance(notes, list) else []
    entry = assemble_revision(fields["segments"][sid], scaffold, original=original, previous=previous)
    fields["decisionNotes"] = valid_notes(decisions, "prompts",
        {"segments": {sid: entry}, "decisionNotes": rows}, plan)


def segment_basis(scoped, notes_only=False, *, scope=None, legacy=False):
    """Compare what this segment needs, independently of whole-episode registration."""
    parts = [("scope",scope)] if scope and not legacy else []
    for entry in scoped:
        role = entry["role"]
        if role == "stage_contract" and entry["name"] in {
                "导演决定落点", "制作补充登记要求", "制作提醒落实", "制作提醒回应契约"}:
            continue
        if entry.get("binary"):
            parts.append((role, entry["sha256"]))
            continue
        text = entry["text"]
        if not legacy and role=="base_version" and text.lstrip().startswith("{"):
            base = json.loads(text)
            for segment in base.get("segments",{}).values():
                if isinstance(segment,dict) and segment.get("txt"):
                    segment.pop("draft",None)
                    segment.pop("displayId",None)
            text = render("prompts",base)
        if not legacy and role=="plan_layout":
            data = json.loads(text)
            data.pop("displayIds",None)
            for segment in (data.get("layout") or {}).get("segments",[]):
                segment.pop("displayId",None)
            text = dumps(data)
        if role in {"director_decisions", "production_supplements", "production_notes",
                    "production_note_assignments"}:
            rows = json.loads(text)
            if isinstance(rows, dict):
                assigned = rows.get("assignments", [])
                rows = [dict(r, instructions=[a.get("reason") for a in assigned
                                if a.get("owner") == "prompts" and a.get("id") == r.get("id")
                                and a.get("reason")]) for r in rows.get("notes", [])]
            projected = []
            for row in rows:
                item = {k:v for k,v in row.items() if k not in
                        {"id", "code", "reportVersionId", "state", "originStage"}}
                if role == "production_supplements":
                    item.pop("reason", None)
                for key in ("scenes", "sceneIds", "instructions"):
                    if isinstance(item.get(key), list):
                        item[key] = sorted(item[key])
                projected.append(item)
            if projected:
                parts.append((role, sorted(projected, key=canonical)))
            continue
        if role == "cast_bindings":
            # The frozen shots and actual image bindings own cast presence.
            continue
        if role == "episode_assets":
            data = [{k:v for k,v in r.items() if k != "name"} for r in json.loads(text)]
            text = sorted(data, key=lambda row: row["assetVersionId"])
        if role == "material_use_conclusions":
            text = json.loads(text)
            for rows in text.values():
                for row in rows or []:
                    row.pop("assessmentId", None)
                    for use in row.get("adoptedUses", []):
                        use.pop("source_version_id", None)
                    for note in row.get("imageNoteConclusions", []):
                        note.pop("noteId", None)
        parts.append((role, text))
    return sha256_bytes(canonical([notes_only, sorted(parts, key=lambda part: part[0])]))


def decode_fields(run, task, result, *, document, notes_only=False):
    if document:
        result = document_to_internal(run,task,result,None,WRITABLE["prompts"])
    else:
        result = bind_writing_reply(run, task, result)
    if result.get("kind") != "draft" or result.get("baseVersionId") != run["base_version_id"]:
        raise ValueError("须提交对应基版的本段提示词")
    fields = {}
    changes = scoped_changes(result["changes"], {"notes"}) if notes_only else result["changes"]
    for c in changes:
        key = c["field"]
        if key not in WRITABLE["prompts"] or c["targetId"] != task["artifact_id"]:
            raise ValueError("稿件字段或目标不符")
        if key in ("decisionNotes", "productionNoteResponses"):
            fields.setdefault(key, []).extend(normalize("prompts",key,c["value"]))
        elif key in fields:
            raise ValueError("稿件字段或目标不符")
        else:
            fields[key] = normalize("prompts",key,c["value"])
    return fields


def validate_entry(wb, db, eid, fields, scaffold, layout, shots, profile=None, *, previous=None, original=None, checks=None):
    sid = layout["id"]
    scaffold = roleassembly.with_cast(scaffold, shots)
    entry = assemble_revision(fields["segments"][sid], scaffold, original=original, previous=previous)
    errors = [p["problem"] for p in check_segment_prompt(
        sid, entry, layout["duration_ms"], layout["strategy"], layout["shots"], windows=shots, profile=profile, checks=checks)]
    text = entry.get("txt")
    foreign = isinstance(text, str) and has_unquoted_chinese(text)
    if foreign:
        errors.append("正文须为英文，仅原语言对白和画面文字可保留中文")
    reference_errors = wb._prompt_reference_errors(db, eid, {sid:entry}, require_observations=False)
    errors.extend(reference_errors)
    if checks is not None:
        checks.update(text=bool(isinstance(text, str) and text.strip()), references=not reference_errors)
        if checks["text"]:
            checks["language"] = not foreign
    if errors:
        if profile and profile.get("maxChars") and isinstance(entry.get("txt"),str):
            from .officialh3 import package_text
            text=entry["txt"] if entry.get("prompt_format")=="happywan" else package_text(entry["txt"])
            if len(text)>profile["maxChars"]:
                raise _OverLength("；".join(errors))
        raise ValueError("；".join(errors))


def _input_keys(entries, scope):
    """Compare a retained reply to today's effective units without changing its frozen identity."""
    values = {e["role"]:e for e in entries}
    plan = json.loads(values["plan_layout"]["text"])
    scaffold = json.loads(values["prompt_scaffold"]["text"])
    result = {}
    for layout in plan["layout"]["segments"]:
        sid = layout["id"]
        if scope and sid not in scope:
            continue
        shots = [s for s in plan["shots"] if s["segment"]==sid]
        result[sid] = segment_basis(scoped_entries(entries,sid,scaffold[sid],layout,shots=shots))
    return result


def replay_keys(entries, scope):
    """Compare actual inputs, independent of checkpoint seals and redundant image metadata."""
    values = {e["role"]:e["text"] for e in entries if not e.get("binary")}
    specs = json.loads(values["prompt_scaffold"])
    if not any(spec.get("assembly") for spec in specs.values()):
        return _input_keys(entries, scope)
    board = json.loads(values["plan_layout"])
    uses = json.loads(values.get("material_use_conclusions", "{}"))
    for sid, spec in specs.items():
        if not spec.get("assembly"):
            continue
        # The seal is checked against the stored manuscript at assembly, not writer input.
        spec.pop("restoredDigest", None)
        specs[sid] = roleassembly.with_cast(spec, [w for w in board["shots"] if w["segment"] == sid])
        hashes = {r["assetVersionId"]:r["sha256"] for r in spec["refs"] if r.get("sha256")}
        for row in uses.get(sid) or []:
            ref = row.get("reference") or {}
            aid = ref.get("assetVersionId")
            if aid in hashes:
                ref.setdefault("sha256", hashes[aid])
    normalized = {"prompt_scaffold":dumps(specs), "material_use_conclusions":dumps(uses)}
    return _input_keys([dict(e, text=normalized[e["role"]]) if e["role"] in normalized else e
                        for e in entries], scope)


def _reply_fields(run, task, outcome, sid, spec, shots, original, windows, *,
                  notes_only, legacy_notes, document=None):
    """Decode a fresh reply or an unchanged original receipt under the same constraints."""
    direct = spec.get("prompt_format") in ("happywan","h3_official")
    result, text = outcome.structured, outcome.text
    if direct:
        targets,required,bounds,limits = windows
        if isinstance(result,str) and text is None:
            text = result
        if text is not None:
            text = segmentintake.unbox(text)
            if targets:
                result = intake.business_value(text) if "{" in text else dict(edits=[segmentintake.patch(text)])
            elif not notes_only and spec.get("assembly") and not text.startswith(("{","[")):
                result = intake.business_value(text)
                if not result:
                    raise ValueError(_DRAFT_ERROR)
            else:
                result = segmentintake.document(text,sid,notes_only=notes_only,legacy_notes=legacy_notes)
        if isinstance(result,dict) and set(result)=={"result"}:
            result = result["result"]
        if isinstance(result,dict) and set(result)=={"fields"} and isinstance(result["fields"],dict):
            result = result["fields"]
        if not isinstance(result,dict) or result.get("kind","draft")!="draft":
            raise ValueError("本段须提交唯一稿件")
        if targets:
            revised = segmentintake.edit_shot(original["txt"],shots,targets,result["edits"],
                                              fixed=spec.get("fixedRoles",()),required=required,bounds=bounds,limits=limits)
            result = dict(segments={sid:dict(original,txt=revised)})
        elif notes_only and set(result)=={"before","after"}:
            result = dict(notes=dumps(result))
        result = segmentintake.segment_document(result,sid)
    if document is None or direct:
        document = isinstance(result,dict) and "changes" not in result
    return decode_fields(run,task,result,document=document,notes_only=notes_only)


def _validate_note(fields, base, sid, note_blocks, legacy_notes):
    if set(fields)!={"notes"} or not isinstance(fields["notes"],str) or not fields["notes"].strip():
        raise ValueError("只提交本段的 notes 备注")
    original_note = note_blocks.get(sid)
    if legacy_notes:
        patch = json.loads(fields["notes"])
        before, after = patch["before"], patch["after"]
        notes = base["notes"]
        if not isinstance(before,str) or not before.strip() or notes.count(before)!=1 or not isinstance(after,str) or not after.strip():
            raise ValueError("须提供能在原备注中唯一定位的原句和修改后文字")
        start=notes.index(before)
        for other,block in note_blocks.items():
            at=notes.index(block)
            if other!=sid and start<at+len(block) and at<start+len(before):
                raise ValueError("备注修改超出本段")
        fields.update(notes=after,previousNoteText=before)
        original_note = before
    if fields["notes"] == original_note:
        raise ValueError("须提交本段备注的实际修改")


def _complete_entry(fields, sid, spec, original, targets):
    direct = spec.get("prompt_format") in ("happywan","h3_official")
    previous_entry = original if targets else None
    fields["segments"] = segment_map(fields.get("segments"), sid)
    if direct:
        entry = fields["segments"][sid]
        if not formatrepair.matching_references(entry,spec["refs"]):
            raise ValueError("回复指定的图版与本段实际附件不符")
        if spec.get("assembly"):
            entry = ordered_reply(entry,spec)
        entry = fields["segments"][sid] = assemble_revision(
            entry,spec,original=original,previous=previous_entry)
        if not isinstance(entry.get("sound",{}),dict):
            raise ValueError("声音明细须为对象")
        if original and targets and original.get("refs")!=spec["refs"]:
            raise ValueError("点名镜头的参考图已改变，不能替换原图")
        if isinstance(entry.get("txt"),str):
            entry["sound"]=segmentintake.sound_for(entry["txt"],entry.get("sound",{}),
                spec.get("sound",{}),original.get("sound") if original else None)


def _scope_key(manifest, base_id, sid, window):
    if not manifest.get("promptSegments"):
        return None
    targets, required, bounds, limits = window
    key = dict(base=base_id, segment=sid, allowed=targets, required=sorted(required),
               limits=sorted(sorted(group) for group in bounds),
               excluded=[p for p in manifest.get("excludedSources", []) if p["segment"] == sid])
    if limits:
        key["originals"] = limits
    return key


def reusable_reply(wb, db, run, task, manifest, saved, *, same_snapshot=False, refreshed=None, retain=False):
    """Validate only the originally requested unit before claiming its saved reply."""
    from .videogroups import frozen_inputs
    sid = saved["segment"]
    entries = frozen_inputs(wb,run,wb.store.manifest_texts(manifest))
    if checkpoint_basis(entries)!=saved["basis"]:
        return False
    scope_path = wb.store.run_dir(run["id"])/"prompt-scope.json"
    if scope_path.is_file():
        manifest = dict(manifest,promptSegments=json.loads(scope_path.read_bytes()))
    base_id = run["base_version_id"]
    base = {}
    if base_id:
        manifest = revision_scope(wb,db,run,manifest,entries)
        base = json.loads(wb._version_of(db,base_id,task["artifact_id"])["content"])
    scope = manifest.get("promptSegments")
    if base_id and (not scope or sid not in scope):
        return False
    source = {e["role"]:e["text"] for e in entries if not e.get("binary")}
    plan = json.loads(source["plan_layout"])
    layout, = [r for r in plan["layout"]["segments"] if r["id"] == sid]
    shots = [r for r in plan["shots"] if r["segment"] == sid]
    scaffold = roleassembly.with_cast(json.loads(source["prompt_scaffold"])[sid],shots)
    notes_only = bool(scope and manifest.get("promptNotesOnly"))
    blocks = saved_note_blocks(db,base_id,base.get("notes","")) if notes_only else {}
    legacy = notes_only and sid not in blocks and bool(base.get("notes"))
    windows = segmentintake.revision_windows(plan,base,manifest)[sid] if scope and not notes_only else ([],[],[],{})
    original = base.get("segments",{}).get(sid)
    fields = _reply_fields(run,task,ExecOutcome(ok=True,structured=saved["result"]),sid,scaffold,shots,
                           original,windows,notes_only=notes_only,legacy_notes=legacy)
    if notes_only:
        _validate_note(fields,base,sid,blocks,legacy)
        return True
    _complete_entry(fields,sid,scaffold,original,windows[0])
    validate_entry(wb,db,task["episode_id"],fields,scaffold,layout,shots,plan.get("videoProfile"),
                   previous=original if windows[0] else None,original=original)
    if refreshed is None:
        refreshed = refresh_retry_inputs(wb, db, task, manifest, entries)
    refreshed = [dict(e,binary=True,sha256=sha256_bytes(e["data"])) if "data" in e else e for e in refreshed]
    # Replaying the original run would also consume the other frozen checkpoints.
    # With changed siblings, only carry this verified segment into the refreshed run.
    compare = scope if same_snapshot else [sid]
    original_keys = replay_keys(entries, compare)
    if sid not in original_keys or original_keys != replay_keys(refreshed, compare):
        return False
    if retain:
        scoped = scoped_entries(entries, sid, scaffold, layout, shots=shots)
        if scope:
            scoped = [e for e in scoped if e["role"] != "base_version"]
            previous = dict(segments={sid: original},
                            notes=saved_note_blocks(db, base_id, base.get("notes", "")).get(sid, ""))
            scoped.append(dict(role="base_version", name="本段原稿", text=render("prompts", previous)))
        key = segment_basis(scoped, scope=_scope_key(manifest, base_id, sid, windows))
        retain_segment_evidence(fields, sid, scaffold, json.loads(source.get("director_decisions", "[]")),
                                plan, previous=original if windows[0] else None, original=original)
        db.execute("INSERT OR IGNORE INTO prompt_segment_result VALUES(?,?,?,?)",
                   (run["task_id"],saved["basis"],sid,dumps(dict(fields, _segmentInput=key))))
    return True


def checkpoint_retained_reply(wb, db, run, task, refreshed):
    """Recover a valid interrupted unit before a retry opens its new input snapshot."""
    from .savedreply import unit
    if run["reason"] != "分段提示词校验失败":
        return
    try:
        manifest, digest = wb.store.load_manifest(run["manifest_relpath"])
        if digest != run["input_hash"] or manifest.get("promptNotesOnly"):
            return
        saved = unit(db, wb, run, run["reason"], repair_prompt_body=True)
        if saved:
            reusable_reply(wb, db, run, task, manifest, saved, refreshed=refreshed, retain=True)
    except (ValueError, TypeError, OSError, AttributeError, KeyError, IndexError, Rejected, Conflict):
        # No proof of an intact reply for the same input: leave the normal repair in charge.
        return


def combined_fields(parts):
    fields = {"segments": {}}
    for part in parts:
        for key, value in part.items():
            if key == "segments":
                fields[key].update(value)
            elif isinstance(value, list):
                items = fields.setdefault(key, [])
                for item in value:
                    if item not in items:
                        items.append(item)
            elif value:
                fields[key] = (fields.get(key, "") + "\n" + value).strip()
    if "productionNoteResponses" in fields:
        from .productionnotes import merge_segment_responses
        fields["productionNoteResponses"] = merge_segment_responses(fields["productionNoteResponses"])
    return fields


def saved_note_blocks(db, version_id, notes):
    """Locate exact per-segment writer notes in a legacy concatenated field."""
    if not version_id or not notes:
        return {}
    rows = db.execute("""WITH RECURSIVE lineage(id,base_id,source_run_id) AS (
        SELECT id,base_id,source_run_id FROM version WHERE id=?
        UNION ALL SELECT v.id,v.base_id,v.source_run_id FROM version v JOIN lineage l ON v.id=l.base_id)
        SELECT p.segment,json_extract(p.fields,'$.notes') AS note FROM lineage l
        JOIN run r ON r.id=l.source_run_id JOIN prompt_segment_result p ON p.task_id=r.task_id
        ORDER BY r.rowid DESC""",(version_id,))
    blocks = {}
    for sid, note in rows:
        if isinstance(note,str) and note.strip() and notes.count(note)==1:
            blocks.setdefault(sid,note)
    return blocks


def legacy_checkpoint(wb, db, task_id, sid, segment_key, scoped, manifest, snapshots, scope_key):
    """Recover the old per-episode checkpoint only from its verified original manifest."""
    for prior in db.execute("""SELECT p.fields,p.basis,r.input_hash,r.manifest_relpath
            FROM prompt_segment_result p JOIN prompt_segment_progress g ON g.basis=p.basis
            JOIN run r ON r.id=g.run_id AND r.task_id=p.task_id
            WHERE p.task_id=? AND p.segment=?
            ORDER BY r.rowid DESC""", (task_id, sid)):
        try:
            if prior["basis"] not in snapshots:
                source, digest = wb.store.load_manifest(prior["manifest_relpath"])
                from .videogroups import frozen_inputs
                frozen = frozen_inputs(wb,{"id":source["runId"]},wb.store.manifest_texts(source))
                if digest != prior["input_hash"] or checkpoint_basis(frozen) != prior["basis"]:
                    continue
                snapshots[prior["basis"]] = (source, frozen)
            source, frozen = snapshots[prior["basis"]]
            if (any(source.get(k)!=manifest.get(k) for k in ("baseVersionId","promptShot","promptInstruction","promptDirective"))
                    or bool(source.get("promptNotesOnly")) != bool(manifest.get("promptNotesOnly"))):
                continue
            original = {e["role"]:e["text"] for e in frozen}
            plan = json.loads(original["plan_layout"])
            layout, = [r for r in plan["layout"]["segments"] if r["id"] == sid]
            shots = [r for r in plan["shots"] if r["segment"] == sid]
            block = json.loads(original["prompt_scaffold"])[sid]
            old = scoped_entries(frozen, sid, block, layout, shots=shots)
            if manifest.get("promptSegments"):
                old = [e for e in old if e["role"] != "base_version"]
                old.extend(e for e in scoped if e["role"] == "base_version")
            notes = bool(manifest.get("promptNotesOnly"))
            recorded = json.loads(prior["fields"]).get("_segmentInput")
            if recorded and recorded!=segment_basis(old,notes,legacy=True):
                continue
            if segment_basis(old,notes,scope=scope_key)==segment_key:
                return dict(prior,fields=dumps(dict(json.loads(prior["fields"]),_segmentInput=segment_key)))
        except (ValueError, TypeError, OSError, KeyError):
            continue


def checkpoint_basis(entries):
    return sha256_bytes(canonical([(e["role"], e["name"], e["sha256"]) for e in entries]))


def segment_work(root, plan, number, sid):
    # The same ordinal can be reassigned after a length split. Never reclaim another scope's reply.
    parts = plan.get("generationMap",{}).get(sid)
    suffix = "-" + sha256_bytes(canonical(parts))[:16] if parts else ""
    return root / f"segment-{number:02d}{suffix}" / "work"


class _OverLength(ValueError):
    pass


class _Paused(Exception):
    pass


class _Stopped(Exception):
    pass


class _SegmentFailure(Exception):
    def __init__(self, sid, reason, diagnostic, outcome=None, receipt=None):
        super().__init__(diagnostic)
        self.sid, self.reason = sid, reason
        self.outcome, self.receipt = outcome, receipt


def write_segments(wb, run, task, manifest, entries):
    rid, tid = run["id"], task["id"]
    basis = checkpoint_basis(entries)
    snapshots = {}
    values = {e["role"]:e for e in entries}
    scaffold = json.loads(values["prompt_scaffold"]["text"])
    plan = json.loads(values["plan_layout"]["text"])
    layouts = plan["layout"]["segments"]
    scope = manifest.get("promptSegments")
    notes_only = bool(scope and manifest.get("promptNotesOnly"))
    base_id = run["base_version_id"]
    base = {}
    note_blocks = {}
    if scope:
        if set(scope)-set(scaffold):
            raise ValueError("局部修订段不属于当前分镜")
        layouts = [item for item in layouts if item["id"] in scope]
        with connect(wb.db_path) as db:
            base = json.loads(db.execute("SELECT content FROM version WHERE id=?",(base_id,)).fetchone()[0])
            note_blocks = saved_note_blocks(db,base_id,base.get("notes",""))
    decisions = json.loads(values["director_decisions"]["text"]) if "director_decisions" in values else []
    report_entry = values.get("production_note_assignments")
    report = json.loads(report_entry["text"]).get("reportVersionId") if report_entry else None
    windows = {}
    if scope and not notes_only:
        windows = segmentintake.revision_windows(plan,base,manifest)
        # Do not start even the first edit if a later target has lost its original attachments.
        for sid,(targets,_,_,_) in windows.items():
            if targets and scaffold[sid].get("prompt_format") in ("happywan","h3_official"):
                if base["segments"].get(sid,{}).get("refs") != scaffold[sid]["refs"]:
                    raise ValueError("点名镜头的参考图已改变，不能替换原图")
        if any(w[0] for w in windows.values()) and not all(w[0] for w in windows.values()):
            if not manifest.get("namedSources"):
                raise ValueError("本次只能处理点名镜头所在段")
    parallel = (run["purpose"] == "create" and not base_id and not scope
                and not manifest.get("stageDialogue") and not manifest.get("segmentRepair")
                and not manifest.get("_savedUnit") and len(layouts) > 1)
    deferred = intake.pending_segment_failure(wb, rid, basis) if parallel and run['reason'] == '取回分段' else None

    def guard(db, stopped):
        if stopped is not None and stopped.is_set():
            raise _Stopped()
        if parallel and pause_requested(db, rid):
            raise _Paused()

    def write_segment(unit, stopped):
        number, layout = unit
        sid = layout["id"]
        shots = [shot for shot in plan.get("shots", []) if shot["segment"] == sid]
        scaffold[sid] = roleassembly.with_cast(scaffold[sid], shots)
        scoped = scoped_entries(entries, sid, scaffold[sid], layout, shots=shots)
        if scope:
            scoped = [e for e in scoped if e["role"]!="base_version"]
            legacy_notes = notes_only and sid not in note_blocks and bool(base.get("notes"))
            previous = dict(segments={sid:base.get("segments",{}).get(sid)},
                            notes=base.get("notes","") if legacy_notes else note_blocks.get(sid,""))
            scoped.append(dict(role="base_version", name="本段原稿", text=render("prompts",previous)))
        happy = scaffold[sid].get("prompt_format") == "happywan"
        direct = happy or scaffold[sid].get("prompt_format") == "h3_official"
        original = base.get('segments',{}).get(sid)
        window = windows.get(sid,([],[],[],{})) if direct else ([],[],[],{})
        targets,required,bounds,limits = window
        if not notes_only and manifest.get("promptShot") and not targets:
            raise ValueError("点名镜头不在本段，保留原稿")
        previous_entry = original if targets else None
        scope_key = _scope_key(manifest, base_id, sid, window)
        segment_key = segment_basis(scoped,notes_only,scope=scope_key)
        with transaction(wb.db_path) as db:
            guard(db, stopped)
            if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                raise _Stopped()
            db.execute("INSERT OR REPLACE INTO prompt_segment_progress VALUES(?,?,?,?)",(rid,basis,sid,len(layouts)))
            prior = db.execute("""SELECT fields,basis FROM prompt_segment_result WHERE task_id=? AND segment=?
                AND (basis=? OR json_extract(fields,'$._segmentInput')=?)
                ORDER BY basis=? DESC,rowid DESC LIMIT 1""", (tid,sid,basis,segment_key,basis)).fetchone()
            if not prior:
                prior = legacy_checkpoint(wb, db, tid, sid, segment_key, scoped, manifest, snapshots,scope_key)
        if not notes_only:
            with connect(wb.db_path) as db:
                problems = wb._prompt_reference_errors(db, task["episode_id"], {sid: scaffold[sid]}, require_observations=False)
            if problems:
                raise _SegmentFailure(sid, PROMPT_INPUT_ERROR, "；".join(problems))
        if prior:
            saved = json.loads(prior["fields"])
            recorded = saved.pop("_segmentInput", None)
            if (recorded is None or recorded == segment_key or
                    (scope and prior["basis"] == basis and recorded == segment_basis(scoped,notes_only,legacy=True))):
                if not notes_only:
                    retain_segment_evidence(saved, sid, scaffold[sid], decisions, plan, previous=previous_entry, original=original)
                if prior["basis"] != basis:
                    with transaction(wb.db_path) as db:
                        if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                            raise _Stopped()
                        db.execute("INSERT OR IGNORE INTO prompt_segment_result VALUES(?,?,?,?)",
                                   (tid,basis,sid,dumps(dict(saved, _segmentInput=segment_key))))
                return saved, None
        if scope:
            visible = dict(previous, segments={sid:_writer_base(original)})
            scoped = [dict(e,text=render("prompts",visible)) if e["role"]=="base_version" else e for e in scoped]
        if manifest.get("promptOrigin")=="system" and manifest.get("promptInstruction","").endswith(_AUTO_SUFFIX):
            scoped = [dict(e,text=e["text"][:-len(_AUTO_SUFFIX)]+"。保留未变化窗口文字。")
                      if e["role"]=="request" and e["text"].endswith(_AUTO_SUFFIX) else e for e in scoped]
        work = segment_work(wb.store.run_dir(rid),plan,number,sid)
        work.mkdir(parents=True, exist_ok=True)
        images = []
        images_loaded = False
        def load_segment_images():
            nonlocal images_loaded
            if images_loaded:
                return
            images_loaded = True
            for e in scoped:
                if e.get("binary"):
                    from .requestimages import RequestImage
                    images.append(RequestImage.original(e, e["name"]))

        repair = manifest.get("segmentRepair", {})
        assembly = scaffold[sid].get("assembly")
        if notes_only:
            submission = dict(kind="notes",legacy=legacy_notes)
        elif targets:
            submission = dict(kind="edits",allowed=targets,minimum=max(len(required),len(bounds)))
        elif assembly:
            fixed = {r["asset"] for r in assembly["roles"] if not r["grid"]}
            submission = dict(kind="events",windows=len(assembly["windows"]),refs=scaffold[sid]["refs"],
                              identity=[r["assetVersionId"] in fixed for r in scaffold[sid]["refs"]])
        else:
            submission = dict(kind="text",refs=scaffold[sid]["refs"]) if direct else None
        cross_run_format_only = (
            repair.get("segment") == sid
            and bool(repair.get("formatOnly"))
            and formatrepair.can_repair_format_only(
                repair.get("previousResponse"),
                failure_origin="envelope",
                kind="draft",
                stage="prompts",
                target_segment_id=sid,
                submission=submission,
                notes_only=notes_only,
                writable=WRITABLE["prompts"],
            )
        )
        if cross_run_format_only and direct and (targets or notes_only):
            # An older receipt may call a change "format only" even when its
            # before text belongs to a different shot or another segment's note.
            try:
                raw = repair["previousResponse"]
                saved = ExecOutcome(ok=True,structured=raw)
                checked = _reply_fields(run,task,saved,sid,scaffold[sid],shots,original,
                                        window,notes_only=notes_only,legacy_notes=legacy_notes)
                if notes_only:
                    _validate_note(checked,base,sid,note_blocks,legacy_notes)
            except (ValueError,KeyError,TypeError,AttributeError):
                cross_run_format_only = False
        if not cross_run_format_only:
            load_segment_images()
        repair_error = None
        shortening = (work/"shortening.json").is_file()
        repair_format_only = False
        last_attempt = corrections.unit_limit(manifest, sid)
        recovering = direct or run['reason'] == '取回分段'
        first_attempt = corrections.unit_start(work, run, manifest, sid, basis) if recovering else 1
        attempts = deque(range(first_attempt, last_attempt + 1))
        while attempts:
            attempt = attempts.popleft()
            with connect(wb.db_path) as db:
                guard(db, stopped)
                if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                    raise _Stopped()
            # Direct manuscripts have one wire format on CLI and API. Resolve the writer only
            # when dispatching, after preparing the segment and checking for an existing receipt.
            slot = None if direct else wb._current_run_slot(run, task, manifest) or {}
            document = False if direct else wb._document_mode(run, task, slot)
            trailer = prompts.draft_trailer("prompts",scoped,
                                            mode="document" if document else "changes")
            trailer += f"\n仅提交本段 {sid}，segments 只含这一段，系统自动绑定段号。txt 为完整官方 H3 英文正文，从 subject_definitions: 起笔，在 detailed_description: 下按播放顺序逐镜另起一行，用 [Shot 1]、[Shot 2] 等连续编号并写出对应动作。保留冻结分镜的连续镜头关系。原语言对白和画面文字用引号。按本段冻结的镜头、时间和图片顺序编写。素材限制和审查意见是写作依据，把它们落实到对应画面，不把评语或修改要求写进正文。"
            if notes_only:
                trailer = prompts.draft_trailer("prompts",scoped,mode="document" if document else "changes")
                trailer += f"\n本次只修 {sid} 的备注。只提交 notes，包含本段完整修正备注。"
                if legacy_notes:
                    trailer += '历史备注没有分段记录，notes 请写含 before、after 的 JSON 文本，逐字引用本段需替换的原句及其修正。'

            material = scoped
            if direct:
                material = [e for e in scoped if not (e["role"]=="stage_contract" and e["name"] in ("prompts.txt","制作补充登记要求"))]
                trailer = f"仅提交本段 {sid}。"+(segmentintake.HAPPY_TRAILER if happy else segmentintake.TRAILER)
                if notes_only:
                    trailer = ("只交【原句】与【改句】两行，唯一定位原备注。" if legacy_notes else "只交本段修改后的完整备注正文。")
                elif targets:
                    trailer = ("只修改点名镜头 "+dumps(targets)+" 的原句，交 edits 数组，每项为 shotId、before、after。"
                               "before 逐字摘录原句，共用连续镜头时只改点名窗口的英文动作，保留时间与原话。不要重写整段。")
            if not notes_only and not cross_run_format_only:
                trailer += "\n交稿前仅对照本次范围的采用分镜、实际引用和用途自查动作、方向、对白、画面文字及图号。上游不改，不另交检查表。"
                if scaffold[sid].get("fixedRoles"):
                    from .fixedvideo import REVISION_WRITER, WRITER
                    trailer += "\n" + (REVISION_WRITER if targets else WRITER)
            local_reply = direct and (notes_only or bool(targets))
            profile = plan.get("videoProfile") or {}
            if assembly or local_reply:
                material = _assembly_material(material, profile,
                                              notes_only=notes_only, targets=targets)
                if targets and assembly:
                    trailer = ("只改当前允许的原句，交 edits 数组，逐项提供 before 和 after。用原句定位，不填编号，"
                               "保留原对白、画面文字和角色归属，只写动作事件，禁止修改固定定义或复述外观。")
                    if outputtemplates.inline(assembly.get("outputTemplate")):
                        trailer += "必要的状态变化随对应镜头动作简述，禁止另列状态块。"
            # A failed manuscript is evidence. Put the sole output example after it, also on resume.
            writing_draft = bool(assembly and not targets and not notes_only)
            repairing_draft = writing_draft and (repair_error is not None or repair.get("segment") == sid)
            if writing_draft:
                trailer, shape = _event_instructions(assembly, profile, scaffold[sid]["refs"])
                material = [dict(role="stage_contract", name="本次交稿", text=shape), *material]
                trailer += "\n" + shape
            instructions = "只补正本段，交稿格式见末尾。" if repairing_draft else trailer
            prompt = prompts.prompt_from(material, instructions, run["purpose"], document=document)
            req_images = list(images)
            if repair.get("segment") == sid:
                prior_reply, issue = repair.get("previousResponse"), repair["error"]
                if writing_draft:
                    prior_reply, issue = _draft_repair_source(prior_reply, issue, assembly, spec=scaffold[sid])
                if local_reply:
                    prompt = local_repair_prompt("" if cross_run_format_only else prompt, prior_reply, [issue], trailer)
                elif attempt == 1 and cross_run_format_only:
                    req_images = []
                    prompt = formatrepair.build_format_only_prompt(
                        instructions, prior_reply, [issue]
                    )
                elif not cross_run_format_only:
                    prompt = wb._format_repair_prompt(prompt, prior_reply, [issue])
            request = ExecRequest(rid,run["purpose"],"draft",prompt,None if document else contracts.writing_schema(),
                                  run["session_mode"],work,run["requested_model"],run["requested_effort"],
                                  int(wb.get_setting("executor_timeout",600)),req_images,manifest.get("executorConnection",{}))
            if direct:
                request.schema = None
                request.reply_format = "text-v2" if notes_only else "segment-v2"
            if repair_error is not None:
                if writing_draft:
                    previous, repair_error = _draft_repair_source(previous, repair_error, assembly, spec=scaffold[sid])
                if local_reply:
                    if repair_format_only:
                        request.images = []
                    request.prompt = local_repair_prompt("" if repair_format_only else prompt, previous, [repair_error], trailer)
                elif repair_format_only:
                    request.images = []
                    request.prompt = formatrepair.build_format_only_prompt(instructions, previous, [repair_error])
                else:
                    load_segment_images()
                    request.images = list(images)
                    request.prompt = wb._format_repair_prompt(prompt, previous, [repair_error])
            if repairing_draft:
                event_rule = ("必要的变化只写在对应 action 里，" if outputtemplates.inline(assembly.get("outputTemplate"))
                              else "临时外观单列在 changes，")
                request.prompt += ("\n上次回包仅作待修原稿。保留原稿中未被指出有误的动作、机位、对白、画面文字和声音。"
                                   "原稿无论中英文，都将描述转成英文，素材用途填入 uses，按窗口把动作放入 action，" + event_rule +
                                   "不照抄固定外观、栏目、编号和时间码。\n" + trailer)
            patch = None
            if repairing_draft:
                retained, problem = ((previous, repair_error) if repair_error is not None
                                     else (prior_reply, issue))
                patch = appearance_plan(retained, problem, scaffold[sid], sid)
                if patch:
                    # No full draft, template sample, images or unrelated fields are sent.
                    request.prompt = patch.prompt()
                    request.images = []
                    request.reply_format = "text-v2"
                    cross_run_format_only = False
            request.attempt = attempt
            from .savedreply import take_unit
            replaying = "_savedUnit" in manifest
            outcome = take_unit(manifest,basis,sid) if replaying else None
            if outcome is None and recovering:
                outcome = intake.recover(wb,request)
            if outcome is None:
                if deferred and attempt == first_attempt:
                    raise _SegmentFailure(sid, 'submission_unknown', f"{sid}：原请求回执缺失，未重新提交")
                from .usageaccounting import record_dispatch_breakdown
                record_dispatch_breakdown(
                    work, f"{sid}-a{attempt}", scoped,
                    prompt=request.prompt, images=request.images,
                    is_format_repair=bool(repair_error is not None or repair.get("segment") == sid),
                )
                response_file = work.parent / f"raw-response-{attempt}.txt"
                fresh = not response_file.exists()
                if direct:
                    with wb._stage_selection_locks[task["episode_id"],"create"]:
                        slot = wb._current_run_slot(run, task, manifest) or {}
                    document = wb._document_mode(run, task, slot)
                try:
                    outcome = wb._send_run_request(run, task, manifest, request, slot=slot, verify_writer=True)
                except SelectionChanged:
                    # Nothing was sent or counted. Rebuild this attempt for the new transport.
                    attempts.appendleft(attempt)
                    continue
                if direct and not outcome.ok and outcome.error_class=="schema" and fresh and response_file.is_file():
                    raw = response_file.read_text(encoding="utf-8")
                    # A complete, unique object still has to pass the same scoped content checks.
                    if isinstance(intake.business_value(raw),dict):
                        outcome = replace(outcome,ok=True,text=raw,error_class=None,diagnostic="")
                if document and not notes_only and not outcome.ok and outcome.error_class == "schema" and fresh and response_file.is_file():
                    repaired = repair_segment_document(response_file.read_text(encoding="utf-8"), sid)
                    if repaired is not None:
                        outcome = replace(outcome, ok=True, structured=repaired, error_class=None, diagnostic="")
            if not outcome.ok and outcome.error_class != "schema":
                raise _SegmentFailure(sid, outcome.error_class, f"{sid}：{outcome.diagnostic}", outcome)
            failure_stage = "schema" if not outcome.ok else "envelope"
            decoded, checks = False, {}
            try:
                if not outcome.ok:
                    raise ValueError(outcome.diagnostic)
                if patch:
                    failure_stage = "content"
                    fixed = patch.apply(outcome.text if outcome.text is not None else outcome.structured)
                    outcome = replace(outcome, text=None, structured=fixed)
                if targets:
                    failure_stage = "content"
                fields = _reply_fields(run,task,outcome,sid,scaffold[sid],shots,original,
                                       window,notes_only=notes_only,
                                       legacy_notes=notes_only and legacy_notes,document=None if replaying else document)
                failure_stage = "content"
                decoded = True
                if report and isinstance(fields.get("productionNoteResponses"), list):
                    fields["productionNoteResponses"] = [dict(item, reportVersionId=report) if isinstance(item, dict) else item
                                                         for item in fields["productionNoteResponses"]]
                if notes_only:
                    _validate_note(fields,base,sid,note_blocks,legacy_notes)
                    break
                _complete_entry(fields,sid,scaffold[sid],original,targets)
                with connect(wb.db_path) as db:
                    validate_entry(wb, db, task["episode_id"], fields, scaffold[sid], layout, shots,
                                   plan.get("videoProfile"), previous=previous_entry, original=original, checks=checks)
                retain_segment_evidence(fields, sid, scaffold[sid], decisions, plan, previous=previous_entry, original=original)
                break
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                if patch:
                    # A malformed patch is never a new manuscript. Preserve the original
                    # scope on the next correction, including a manual resume.
                    previous = retained
                    if not isinstance(exc, roleassembly.AppearanceError):
                        exc = ValueError(roleassembly.APPEARANCE_ERROR + "。定点补正未通过：" + str(exc))
                else:
                    previous = outcome.text if outcome.text is not None else outcome.structured
                if previous is None:
                    raw = work.parent / f"raw-response-{attempt}.txt"
                    if raw.is_file():
                        previous = raw.read_text(encoding="utf-8")
                format_ok = not patch and formatrepair.can_repair_format_only(
                    previous,
                    failure_origin=failure_stage,
                    kind="draft",
                    stage="prompts",
                    target_segment_id=sid,
                    submission=submission,
                    notes_only=notes_only,
                    writable=WRITABLE["prompts"],
                )
                if not corrections.unit_failure(work, run, manifest, sid, basis, attempt, exc,
                                                decoded=decoded, checks=checks, format_only=format_ok):
                    if (isinstance(exc,_OverLength) and shortening
                            and run["purpose"]=="create" and not base_id and not scope and not deferred
                            and not manifest.get("stageDialogue") and not manifest.get("_savedUnit")
                            and len(plan.get("generationMap",{}).get(sid,[]))>1):
                        return sid, None
                    receipt = dict(segment=sid, error=str(exc), initialError=repair_error or repair.get("error"), previousResponse=previous, formatOnly=format_ok)
                    if parallel:
                        (work.parent / "segment-repair.json").write_bytes(canonical(receipt))
                    raise _SegmentFailure(sid, "分段提示词校验失败", f"{sid}：{exc}", outcome, receipt)
                repair_error = str(exc)
                shortening = isinstance(exc,_OverLength)
                if shortening:
                    write_atomic(work/"shortening.json",canonical(dict(segment=sid,limit=plan["videoProfile"]["maxChars"])))
                repair_format_only = format_ok
        with transaction(wb.db_path) as db:
            status = db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0]
            if status != "running":
                # A sibling may have stopped the run after this valid reply arrived.
                if not parallel or status != "stopped" or db.execute(
                        "SELECT 1 FROM run WHERE task_id=? AND rowid>(SELECT rowid FROM run WHERE id=?)",
                        (tid, rid)).fetchone():
                    raise _Stopped()
            db.execute("INSERT INTO prompt_segment_result VALUES(?,?,?,?) ON CONFLICT(task_id,basis,segment) DO UPDATE SET fields=excluded.fields",(tid,basis,sid,dumps(dict(fields, _segmentInput=segment_key))))
        corrections.unit_passed(work, run, manifest, sid, basis, attempt)
        return fields, outcome

    units = list(enumerate(layouts, 1))
    failures = {}

    def write_initial(unit, stopped):
        try:
            return write_segment(unit, stopped)
        except _SegmentFailure as error:
            failures[error.sid] = error
            raise

    try:
        if deferred:
            # A retry of the accepted request is a retrieval only. Restore the
            # other failure after saving this response, before any fresh work.
            unit, = [u for u in units if u[1]['id'] == deferred['pending']]
            write_segment(unit, None)
            failed = ExecOutcome(False, error_class=deferred['reason'],
                                 quota_resets_at=deferred.get('quotaResetsAt'))
            raise _SegmentFailure(deferred['failed'], deferred['reason'], deferred['diagnostic'],
                                  failed, deferred.get('receipt'))
        if parallel:
            results = []
            # Finish both validations (including a possible correction) before
            # dispatching the next pair. Neither worker can finish the parent.
            for offset in range(0, len(units), 2):
                results.extend(ordered_pair_map(units[offset:offset+2], write_initial,
                                                ordered_start=True, before_dispatch=guard))
        else:
            results = [write_segment(unit, None) for unit in units]
    except _Paused:
        return requeue_paused(wb, rid)
    except _Stopped:
        return []
    except _SegmentFailure as error:
        pending = [e for e in failures.values() if e.reason == 'submission_unknown']
        if len(failures) == 2 and len(pending) == 1:
            ordinary, = [e for e in failures.values() if e is not pending[0]]
            error = pending[0]
            write_atomic(wb.store.run_dir(rid) / 'segment-pending-failure.json', canonical(dict(
                runId=rid, basis=basis, pending=error.sid, failed=ordinary.sid, reason=ordinary.reason,
                diagnostic=str(ordinary), receipt=ordinary.receipt,
                quotaResetsAt=ordinary.outcome.quota_resets_at if ordinary.outcome else None)))
        if error.receipt:
            (wb.store.run_dir(rid) / "segment-repair.json").write_bytes(canonical(error.receipt))
        with transaction(wb.db_path) as db:
            db.execute("UPDATE prompt_segment_progress SET current_segment=? WHERE run_id=?", (error.sid, rid))
            return wb._finish(rid, "waiting_quota" if error.reason == "quota" else "failed",
                              reason=error.reason, diagnostic=str(error), outcome=error.outcome, db=db)
    with connect(wb.db_path) as db:
        if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
            return []
    split = [part for part,_ in results if isinstance(part,str)]
    if split:
        from .videogroups import split_unfinished
        fresh = split_unfinished(wb,run,task,manifest,entries,plan,split)
        return write_segments(wb,run,task,manifest,fresh) if fresh else []
    parts = [part for part, _ in results]
    outcome = next((out for _, out in reversed(results) if out is not None), ExecOutcome(ok=True))
    fields = combined_fields(parts)
    if scope:
        notes = base.get("notes","")
        replacements = []
        additions = []
        for layout,part in zip(layouts,parts):
            sid = layout["id"]
            note = part.get("notes")
            if not note:
                continue
            previous_note = part.get("previousNoteText") or note_blocks.get(sid)
            if previous_note:
                start = notes.index(previous_note)
                replacements.append((start,start+len(previous_note),note))
            else:
                additions.append(note)
        last_start = len(notes)
        for start,end,note in sorted(replacements,reverse=True):
            if end>last_start:
                raise ValueError("两个分段的备注修改范围重叠")
            notes = notes[:start]+note+notes[end:]
            last_start = start
        extra = fields.get("supplements")
        fields = {key:value for key,value in fields.items() if key in ("segments","decisionNotes")}
        if extra:
            inherited = list(base.get("supplements",[]))
            fields["supplements"] = inherited + [s for s in extra if s not in inherited]
        if notes_only:
            fields = {}
        if replacements or additions:
            fields["notes"] = "\n".join(filter(None,[notes,*additions]))
    changes = [dict(targetId=task["artifact_id"],field=k,value=v if isinstance(v,str) else dumps(v))
               for k,v in fields.items()]
    outcome.structured = dict(schemaVersion=1,kind="draft",runId=rid,inputFingerprint=run["input_hash"],
                              baseVersionId=base_id,changes=changes)
    dialogue = manifest.get("stageDialogue")
    if dialogue:
        outcome.structured.update(reply="", directorRequest=dialogue["request"])
        if dialogue.get("auto"):
            outcome.structured["removedIds"] = []
        _, errors = wb._check_stage_dialogue(run, task, dialogue, outcome.structured)
    else:
        errors = wb._precheck(run,task,"draft",outcome.structured)
    if errors:
        return wb._finish(rid,"failed",reason="整稿校验失败",diagnostic="；".join(errors),outcome=outcome)
    (wb.store.run_dir(rid)/"result.json").write_bytes(canonical(outcome.structured))
    return wb._ingest(rid,"draft",outcome,0,dialogue=manifest.get("stageDialogue"))
