"""Write each video segment in its own request and checkpoint validated replies."""
import json
import re
from collections import deque
from dataclasses import replace
from pathlib import Path

from . import contracts, formatrepair, prompts, shotrefs, segmentintake, intake
from .decisions import valid_notes
from .db import connect, dumps, transaction
from .executors.base import ExecOutcome, ExecRequest
from .filmroles import SelectionChanged
from .officialh3 import has_unquoted_chinese
from .parallelunits import ordered_pair_map, pause_requested, requeue_paused
from .promptassembly import assemble
from .replyformat import bind_writing_reply, document_to_internal, scoped_changes
from .stages import WRITABLE, check_segment_prompt, normalize, render
from .storage import canonical, sha256_bytes, write_atomic

PROMPT_INPUT_ERROR = "分段提示词输入校验失败"
PROMPT_REPEAT_ERROR = "09 原段补正后仍未通过，已保留已完成段"


def scope_outline(plan):
    """Small shot index for locating a change without sending the episode manuscript."""
    result = {s["id"]: [] for s in plan.get("segments", [])}
    for shot in plan.get("shots", []):
        result.setdefault(shot["segment"], []).append({
            "id": shot["id"], "action": str(shot.get("action") or "")[:160],
            **({"sourceSegment":shot["sourceSegment"]} if shot.get("sourceSegment") else {}),
        })
    return result


def revision_index(entries, base, notes_only, dialogue):
    keep = {"request", "format_repair_source", "director_decisions", "citation", "stage_status",
            "conversation", "production_note_assignments", "repair_scope", "trial_reference"}
    if dialogue:
        keep.update(('method','step_requirements','cooperation'))
    result = [e for e in entries if e["role"] in keep or (e.get("binary") and e["name"].startswith("附件"))]
    fields = {"notes": base.get("notes", "")} if notes_only else {k:v for k,v in base.items() if k != "segments"}
    result.append(dict(role="base_version", name="原稿备注与记录", text=dumps(fields)))
    if not notes_only:
        plan = next((json.loads(e["text"]) for e in entries if e["role"] == "plan_layout"), {})
        outline = scope_outline(dict(segments=plan.get("layout", {}).get("segments", []), shots=plan.get("shots", [])))
        result.append(dict(role="segment_index", name="可定位段与镜头", text=dumps(outline)))
        # An interactive question or cross-stage check can cite the current text
        # of the named shots. Explicit read-only discussions use their normal input.
        if dialogue:
            from .planwriting import mentioned_plan_segments
            material = "\n".join(e["text"] for e in result if e["role"] in ("request","repair_scope"))
            ids = mentioned_plan_segments(dict(segments=plan.get("layout", {}).get("segments", []), shots=plan.get("shots", [])), material)
            if ids:
                excerpts = {sid:base["segments"][sid] for sid in ids if sid in base.get("segments", {})}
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
    instruction = manifest.get("promptInstruction","")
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
    original = dict(task, promptSegments=header.get("promptSegments"))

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
    scenes = {(shot.get("origin") or {}).get("scene") for shot in shots} - {None, ""}
    for entry in entries:
        if entry["role"] == "script_scene_source":
            scenes.update(r["sceneId"] for r in json.loads(entry["text"])["segments"].get(sid, []))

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
            e = dict(e, text="沿用项目角色、画面、动作、声音与原文要求。旧格式的分栏、固定块和语言指令不适用，按本集 HappyWan 模板组织英文正文。\n"+text)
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
                data = dict(layout=dict(segments=[layout]), shots=[s for s in data["shots"] if s["segment"] == sid])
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


def retain_segment_evidence(fields, sid, scaffold, decisions, plan):
    """A legacy quotation is optional and must come from this segment."""
    if "decisionNotes" not in fields:
        return
    notes = fields["decisionNotes"]
    rows = [dict(n, segmentId=sid) for n in notes if isinstance(n, dict)
            and n.get("segmentId", sid) == sid] if isinstance(notes, list) else []
    entry = assemble(fields["segments"][sid], scaffold)
    fields["decisionNotes"] = valid_notes(decisions, "prompts",
        {"segments": {sid: entry}, "decisionNotes": rows}, plan)


def segment_basis(scoped, notes_only=False):
    """Compare what this segment needs, independently of whole-episode registration."""
    parts = []
    for entry in scoped:
        role = entry["role"]
        if role == "stage_contract" and entry["name"] in {
                "导演决定落点", "制作补充登记要求", "制作提醒落实", "制作提醒回应契约"}:
            continue
        if entry.get("binary"):
            parts.append((role, entry["sha256"]))
            continue
        text = entry["text"]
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


def validate_entry(wb, db, eid, fields, scaffold, layout, shots, profile=None):
    sid = layout["id"]
    entry = assemble(fields["segments"][sid], scaffold)
    errors = [p["problem"] for p in check_segment_prompt(
        sid, entry, layout["duration_ms"], layout["strategy"], layout["shots"], windows=shots, profile=profile)]
    if has_unquoted_chinese(entry.get("txt", "")):
        errors.append("正文须为英文，仅原语言对白和画面文字可保留中文")
    errors.extend(wb._prompt_reference_errors(db, eid, {sid:entry}, require_observations=False))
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


def reusable_reply(wb, db, run, task, manifest, saved):
    """Check a manual retry locally before claiming the old response instead of a new request."""
    if manifest.get("promptNotesOnly"):
        return False
    raw = saved["result"]
    sid = saved["segment"]
    fields = decode_fields(run, task, raw, document=isinstance(raw, dict) and "changes" not in raw)
    fields["segments"] = segment_map(fields.get("segments"), sid)
    from .videogroups import frozen_inputs
    entries = frozen_inputs(wb,run,wb.store.manifest_texts(manifest))
    source = {e["role"]:e["text"] for e in entries}
    plan = json.loads(source["plan_layout"])
    layout, = [r for r in plan["layout"]["segments"] if r["id"] == sid]
    shots = [r for r in plan["shots"] if r["segment"] == sid]
    scaffold = json.loads(source["prompt_scaffold"])[sid]
    validate_entry(wb, db, task["episode_id"], fields, scaffold, layout, shots, plan.get("videoProfile"))
    scope_path = wb.store.run_dir(run["id"])/"prompt-scope.json"
    scope = json.loads(scope_path.read_bytes()) if scope_path.is_file() else manifest.get("promptSegments")
    refreshed = refresh_retry_inputs(wb, db, task, dict(manifest,promptSegments=scope), entries)
    refreshed = [dict(e,binary=True,sha256=sha256_bytes(e["data"])) if "data" in e else e for e in refreshed]
    return _input_keys(entries,scope) == _input_keys(refreshed,scope)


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


def legacy_checkpoint(wb, db, task_id, sid, segment_key, scoped, manifest, snapshots):
    """Recover the old per-episode checkpoint only from its verified original manifest."""
    for prior in db.execute("""SELECT p.fields,p.basis,r.input_hash,r.manifest_relpath
            FROM prompt_segment_result p JOIN prompt_segment_progress g ON g.basis=p.basis
            JOIN run r ON r.id=g.run_id AND r.task_id=p.task_id
            WHERE p.task_id=? AND p.segment=? AND json_type(p.fields,'$._segmentInput') IS NULL
            ORDER BY r.rowid DESC""", (task_id, sid)):
        try:
            if prior["basis"] not in snapshots:
                source, digest = wb.store.load_manifest(prior["manifest_relpath"])
                frozen = wb.store.manifest_texts(source)
                if digest != prior["input_hash"] or checkpoint_basis(frozen) != prior["basis"]:
                    continue
                snapshots[prior["basis"]] = (source, frozen)
            source, frozen = snapshots[prior["basis"]]
            if (source.get("baseVersionId") != manifest.get("baseVersionId")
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
            if segment_basis(old, bool(manifest.get("promptNotesOnly"))) == segment_key:
                return prior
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
    instruction = task["goal"] if "goal" in task.keys() else ""
    instruction = manifest.get("promptShot") or manifest.get("promptInstruction") or (manifest.get("stageDialogue") or {}).get("request") or instruction
    if scope and not notes_only and len(layouts) > 1:
        named = segmentintake.named_shots(plan['shots'], instruction, single_segment=False)
        if named and {s['segment'] for s in plan['shots'] if s['id'] in named} != set(scope):
            raise ValueError("本次只能处理点名镜头所在段")
        if not named and re.search(r'第\s*\d+\s*(?:个\s*)?镜|\[Shot\s+\d+\]',instruction,re.I):
            raise ValueError("点名镜头无法唯一对应分段，保留原稿")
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
        targets = segmentintake.named_shots(shots, instruction, single_segment=len(layouts)==1,
                                             source=original["txt"]) if direct and original and not notes_only else []
        if manifest.get("promptShot") and not targets:
            raise ValueError("点名镜头不在本段，保留原稿")
        segment_key = segment_basis(scoped, notes_only)
        with transaction(wb.db_path) as db:
            guard(db, stopped)
            if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                raise _Stopped()
            db.execute("INSERT OR REPLACE INTO prompt_segment_progress VALUES(?,?,?,?)",(rid,basis,sid,len(layouts)))
            prior = db.execute("""SELECT fields,basis FROM prompt_segment_result WHERE task_id=? AND segment=?
                AND (basis=? OR json_extract(fields,'$._segmentInput')=?)
                ORDER BY basis=? DESC,rowid DESC LIMIT 1""", (tid,sid,basis,segment_key,basis)).fetchone()
            if not prior:
                prior = legacy_checkpoint(wb, db, tid, sid, segment_key, scoped, manifest, snapshots)
        if not notes_only:
            with connect(wb.db_path) as db:
                problems = wb._prompt_reference_errors(db, task["episode_id"], {sid: scaffold[sid]}, require_observations=False)
            if problems:
                raise _SegmentFailure(sid, PROMPT_INPUT_ERROR, "；".join(problems))
        if prior:
            saved = json.loads(prior["fields"])
            recorded = saved.pop("_segmentInput", None)
            if recorded is None or recorded == segment_key:
                if not notes_only:
                    retain_segment_evidence(saved, sid, scaffold[sid], decisions, plan)
                if prior["basis"] != basis:
                    with transaction(wb.db_path) as db:
                        if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                            raise _Stopped()
                        db.execute("INSERT OR IGNORE INTO prompt_segment_result VALUES(?,?,?,?)",
                                   (tid,basis,sid,dumps(dict(saved, _segmentInput=segment_key))))
                return saved, None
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
        cross_run_format_only = (
            repair.get("segment") == sid
            and bool(repair.get("formatOnly"))
            and formatrepair.can_repair_format_only(
                repair.get("previousResponse"),
                failure_origin="envelope",
                kind="draft",
                stage="prompts",
                target_segment_id=sid,
                notes_only=notes_only,
                writable=WRITABLE["prompts"],
            )
        )
        if not cross_run_format_only:
            load_segment_images()
        repair_error = None
        shortening = (work/"shortening.json").is_file()
        repair_format_only = False
        last_attempt = 1 if manifest.get("_savedUnit") or repair.get("segment") == sid else 2
        recovering = direct or run['reason'] == '取回分段'
        first_attempt = 2 if recovering and any((work/name).is_file() for name in ("intake-2.json","api-dispatch-2.json")) else 1
        attempts = deque(range(first_attempt, max(first_attempt,last_attempt) + 1))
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
                if targets:
                    trailer = ("只修改点名镜头 "+dumps(targets)+" 的原句，交 edits 数组，每项为 shotId、before、after。"
                               "before 逐字摘录原句，共用连续镜头时只改点名窗口的英文动作，保留时间与原话。不要重写整段。")
            prompt = prompts.prompt_from(material, trailer, run["purpose"], document=document)
            req_images = list(images)
            if repair.get("segment") == sid:
                if attempt == 1 and cross_run_format_only:
                    req_images = []
                    prompt = formatrepair.build_format_only_prompt(
                        trailer, repair.get("previousResponse"), [repair["error"]]
                    )
                elif not cross_run_format_only:
                    prompt = wb._format_repair_prompt(prompt, repair.get("previousResponse"), [repair["error"]])
            request = ExecRequest(rid,run["purpose"],"draft",prompt,None if document else contracts.writing_schema(),
                                  run["session_mode"],work,run["requested_model"],run["requested_effort"],
                                  int(wb.get_setting("executor_timeout",600)),req_images,manifest.get("executorConnection",{}))
            if direct:
                request.schema = None
                request.reply_format = "text-v2" if notes_only else "segment-v2"
            if repair_error is not None:
                if repair_format_only:
                    request.images = []
                    request.prompt = formatrepair.build_format_only_prompt(trailer, previous, [repair_error])
                else:
                    load_segment_images()
                    request.images = list(images)
                    request.prompt = wb._format_repair_prompt(prompt, previous, [repair_error])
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
                if document and not notes_only and not outcome.ok and outcome.error_class == "schema" and fresh and response_file.is_file():
                    repaired = repair_segment_document(response_file.read_text(encoding="utf-8"), sid)
                    if repaired is not None:
                        outcome = replace(outcome, ok=True, structured=repaired, error_class=None, diagnostic="")
            if not outcome.ok and outcome.error_class != "schema":
                raise _SegmentFailure(sid, outcome.error_class, f"{sid}：{outcome.diagnostic}", outcome)
            failure_stage = "schema" if not outcome.ok else "envelope"
            try:
                if not outcome.ok:
                    raise ValueError(outcome.diagnostic)
                result = outcome.structured
                if targets:
                    if outcome.text is not None:
                        text = segmentintake.unbox(outcome.text)
                        result = intake.legacy_value(text) if text.startswith('{') else dict(edits=[segmentintake.patch(text)])
                    revised = segmentintake.edit_shot(original["txt"],shots,targets,result["edits"])
                    result = dict(segments={sid:dict(original,txt=revised)})
                elif direct and outcome.text is not None:
                    result = segmentintake.document(outcome.text,sid,notes_only=notes_only,legacy_notes=notes_only and legacy_notes)
                if replaying or direct:
                    document = isinstance(result,dict) and "changes" not in result
                fields = decode_fields(run, task, result, document=document, notes_only=notes_only)
                failure_stage = "content"
                if report and isinstance(fields.get("productionNoteResponses"), list):
                    fields["productionNoteResponses"] = [dict(item, reportVersionId=report) if isinstance(item, dict) else item
                                                         for item in fields["productionNoteResponses"]]
                if notes_only:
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
                    break
                fields["segments"] = segment_map(fields.get("segments"), sid)
                if direct:
                    entry = fields["segments"][sid]
                    if not isinstance(entry.get("sound",{}),dict):
                        raise ValueError("声音明细须为对象")
                    if original and targets and original.get("refs")!=scaffold[sid]["refs"]:
                        raise ValueError("点名镜头的参考图已改变，不能替换原图")
                    if isinstance(entry.get("txt"),str):
                        entry["sound"]=segmentintake.sound_for(entry["txt"],entry.get("sound",{}),
                            scaffold[sid].get("sound",{}),original.get("sound") if original else None)
                        if original:
                            segmentintake.preserve_audio(entry,original)
                with connect(wb.db_path) as db:
                    validate_entry(wb, db, task["episode_id"], fields, scaffold[sid], layout, shots, plan.get("videoProfile"))
                retain_segment_evidence(fields, sid, scaffold[sid], decisions, plan)
                break
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                previous = outcome.text if outcome.text is not None else outcome.structured
                if previous is None:
                    raw = work.parent / f"raw-response-{attempt}.txt"
                    if raw.is_file():
                        previous = raw.read_text(encoding="utf-8")
                format_ok = formatrepair.can_repair_format_only(
                    previous,
                    failure_origin=failure_stage,
                    kind="draft",
                    stage="prompts",
                    target_segment_id=sid,
                    notes_only=notes_only,
                    writable=WRITABLE["prompts"],
                )
                if attempt >= last_attempt:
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
                repair_format_only = format_ok and not direct
        with transaction(wb.db_path) as db:
            status = db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0]
            if status != "running":
                # A sibling may have stopped the run after this valid reply arrived.
                if not parallel or status != "stopped" or db.execute(
                        "SELECT 1 FROM run WHERE task_id=? AND rowid>(SELECT rowid FROM run WHERE id=?)",
                        (tid, rid)).fetchone():
                    raise _Stopped()
            db.execute("INSERT INTO prompt_segment_result VALUES(?,?,?,?) ON CONFLICT(task_id,basis,segment) DO UPDATE SET fields=excluded.fields",(tid,basis,sid,dumps(dict(fields, _segmentInput=segment_key))))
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
