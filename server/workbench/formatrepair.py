"""Safe gating and compact prompts for outer format/envelope-only repairs."""
import json
import re
from typing import Any


FORMAT_FAILURE_ORIGINS = frozenset({"schema", "envelope", "format_precheck"})
_FENCE_RE = re.compile(r"```(?:[A-Za-z0-9_-]+)?[ \t]*\r?\n?([\s\S]*?)```")
_PROTOCOL_META_KEYS = frozenset({
    "schemaVersion",
    "kind",
    "runId",
    "inputFingerprint",
    "reviewedVersionId",
    "baseVersionId",
    "reply",
    "directorRequest",
    "removedIds",
    "pass",
    "changes",
    "fields",
    "result",
})
_CORE_CREATE_KEYS = {
    "story": ("synopsis",),
    "characters": ("characters",),
    "world": ("rules",),
    "treatment": ("scenes",),
    "script": ("scenes",),
    "stress": ("retelling", "diagnosis"),
    "asset_design": ("assets",),
    "acting": ("scenes",),
    "plan": ("segments", "shots"),
    "prompts": ("segments",),
    "publish": ("title", "body"),
}


def _has_nonempty_value(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple, set)):
        return bool(value)
    return True


def _maybe_parse_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text[0] not in "[{":
        return value
    try:
        return json.loads(text)
    except ValueError:
        return value


def extract_complete_json_value(previous_reply: Any, *, allow_list: bool = False) -> dict | list | None:
    """Parse a complete outer JSON value (with optional Markdown fence or prose).

    Never scans past the first opening JSON delimiter; truncated replies and
    unclosed code fences strictly return None.
    """
    accepted = (dict, list) if allow_list else (dict,)
    if isinstance(previous_reply, accepted):
        return previous_reply
    if not isinstance(previous_reply, str):
        return None
    stripped = previous_reply.strip()
    if not stripped:
        return None

    try:
        direct = json.loads(stripped)
        if isinstance(direct, accepted):
            return direct
    except ValueError:
        pass

    blocks = list(_FENCE_RE.finditer(stripped))
    if blocks:
        outside = _FENCE_RE.sub("", stripped)
        if len(blocks) != 1 or "```" in outside or any(c in outside for c in "{}[]"):
            return None
        try:
            parsed = json.loads(blocks[0].group(1))
        except ValueError:
            return None
        return parsed if isinstance(parsed, accepted) else None

    if "```" in stripped:
        return None

    starts = [stripped.find("{")]
    if allow_list:
        starts.append(stripped.find("["))
    valid_starts = [idx for idx in starts if idx >= 0]
    if not valid_starts:
        return None
    first_idx = min(valid_starts)
    decoder = json.JSONDecoder()
    try:
        parsed, end = decoder.raw_decode(stripped, first_idx)
    except ValueError:
        return None
    if not isinstance(parsed, accepted):
        return None
    rest = stripped[end:].strip()
    if rest and (rest[0] in ",:]}{[\"'`" or "```" in rest or "{" in rest):
        return None
    return parsed


def extract_complete_json(previous_reply: Any) -> dict | None:
    """Parse a complete JSON object from a raw or structured model reply."""
    value = extract_complete_json_value(previous_reply, allow_list=False)
    return value if isinstance(value, dict) else None


def _unwrap_result_wrapper(payload: dict) -> dict:
    inner = payload.get("result")
    if isinstance(inner, dict) and (
        "kind" in inner or "changes" in inner or "fields" in inner
    ):
        return inner
    return payload


def _extract_draft_fields(payload: dict, writable: tuple[str, ...] = ()) -> dict[str, Any]:
    payload = _unwrap_result_wrapper(payload)
    if isinstance(payload.get("fields"), dict):
        return {k: _maybe_parse_json(v) for k, v in payload["fields"].items() if isinstance(k, str)}
    if isinstance(payload.get("changes"), list):
        extracted: dict[str, Any] = {}
        for item in payload["changes"]:
            if not isinstance(item, dict) or not isinstance(item.get("field"), str):
                return {}
            extracted[item["field"]] = _maybe_parse_json(item.get("value"))
        return extracted
    allowed = set(writable)
    return {
        k: _maybe_parse_json(v)
        for k, v in payload.items()
        if isinstance(k, str)
        and k not in _PROTOCOL_META_KEYS
        and (not allowed or k in allowed)
    }


def _check_review_content(payload: dict) -> bool:
    if isinstance(payload.get("review"), dict):
        payload = payload["review"]
    decision = payload.get("decision")
    if decision not in ("pass", "return", "uncertain"):
        return False
    observations = payload.get("observations")
    if not isinstance(observations, list) or not observations:
        return False
    for obs in observations:
        if not isinstance(obs, dict):
            return False
        evidence = obs.get("evidence")
        if not isinstance(evidence, str) or len(evidence.strip()) < 2:
            return False
    issues = payload.get("issues", [])
    if issues is not None and not isinstance(issues, list):
        return False
    for issue in issues or ():
        if not isinstance(issue, dict):
            return False
        reason = issue.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return False
    return not issues if decision == "pass" else bool(issues)


def _check_image_assess_content(payload: dict | list, image_assessment: dict | None) -> bool:
    if not isinstance(image_assessment, dict):
        return False
    version_ids = image_assessment.get("versionIds") or []
    if not version_ids:
        return False
    observation_only = bool(image_assessment.get("observationOnly"))
    candidate: Any = payload
    if isinstance(payload, dict):
        if "reply" in payload:
            candidate = _maybe_parse_json(payload.get("reply"))
        elif "items" in payload and isinstance(payload["items"], list):
            candidate = payload["items"]
        elif "assessments" in payload and isinstance(payload["assessments"], list):
            candidate = payload["assessments"]
    if isinstance(candidate, dict):
        candidate = [candidate]
    if not isinstance(candidate, list) or len(candidate) != len(version_ids):
        if (
            observation_only
            and len(version_ids) == 1
            and isinstance(payload, dict)
            and isinstance(payload.get("reply"), str)
            and payload["reply"].strip()
            and not payload["reply"].strip().startswith(("```", "[", "{"))
        ):
            return True
        return False
    seen = set()
    for item in candidate:
        if not isinstance(item, dict):
            return False
        vid = item.get("versionId")
        obs = item.get("observation")
        if not isinstance(vid, str) or not isinstance(obs, str) or not obs.strip():
            return False
        if not observation_only:
            verdict = item.get("verdict")
            if not isinstance(verdict, str) or not verdict.strip():
                return False
        seen.add(vid)
    return seen == set(version_ids)


def _check_bounded_judgment_content(payload: dict, judgment_kind: str | None) -> bool:
    inner: Any = None
    if "reply" in payload:
        inner = _maybe_parse_json(payload.get("reply"))
    else:
        stripped = {
            k: v
            for k, v in payload.items()
            if k not in ("schemaVersion", "kind", "runId", "inputFingerprint", "baseVersionId", "changes", "fields", "removedIds", "directorRequest")
        }
        if stripped:
            inner = stripped
    if not isinstance(inner, dict) or not any(_has_nonempty_value(v) for v in inner.values()):
        return False
    if judgment_kind == "返修独审复看":
        opinion = inner.get("opinion")
        return isinstance(opinion, str) and bool(opinion.strip())
    return True


def _check_plan_batch_content(fields: dict, batch_specs: list[dict]) -> bool:
    raw_segments = _maybe_parse_json(fields.get("segments"))
    if not isinstance(raw_segments, list) or not raw_segments:
        return False
    spec_by_id = {s["id"]: s for s in batch_specs}
    batch_ids = [s["id"] for s in batch_specs]

    nested_shots: dict[str, list[dict]] = {}
    if len(raw_segments) == len(batch_specs) and all(isinstance(s, dict) and not s.get("id") for s in raw_segments):
        for spec, seg in zip(batch_specs, raw_segments):
            if isinstance(seg.get("shots"), list):
                nested_shots[spec["id"]] = seg["shots"]
    else:
        matched: set[str] = set()
        for seg in raw_segments:
            if not isinstance(seg, dict):
                return False
            sid = seg.get("id")
            if not isinstance(sid, str) or sid.strip() not in spec_by_id or sid.strip() in matched:
                return False
            sid = sid.strip()
            matched.add(sid)
            if isinstance(seg.get("shots"), list):
                nested_shots[sid] = seg["shots"]
        if matched != set(batch_ids):
            return False

    shots_by_seg: dict[str, list[dict]] = {sid: [] for sid in batch_ids}
    raw_shots = _maybe_parse_json(fields.get("shots"))
    if isinstance(raw_shots, list) and raw_shots:
        for item in raw_shots:
            if not isinstance(item, dict):
                return False
            sid = item.get("segment")
            if (not isinstance(sid, str) or not sid.strip()) and len(batch_ids) == 1:
                sid = batch_ids[0]
            elif isinstance(sid, str):
                sid = sid.strip()
            if sid not in shots_by_seg:
                return False
            shots_by_seg[sid].append(item)
    elif nested_shots:
        for sid in batch_ids:
            shots_by_seg[sid] = [s for s in nested_shots.get(sid, []) if isinstance(s, dict)]
    else:
        return False

    for spec in batch_specs:
        seg_shots = shots_by_seg[spec["id"]]
        if not seg_shots:
            return False
        total_ms = 0
        for shot in seg_shots:
            dur = shot.get("duration_ms")
            if type(dur) is not int or dur not in (1000, 2000, 3000):
                return False
            if not isinstance(shot.get("action"), str) or not shot["action"].strip():
                return False
            if not isinstance(shot.get("camera"), str) or not shot["camera"].strip():
                return False
            total_ms += dur
        if total_ms != spec["duration_ms"]:
            return False
    return True


def matching_references(entry, refs):
    """A submitted image identity cannot contradict the frozen upload it describes."""
    supplied = entry.get("refs")
    if refs is None or not supplied:
        return True
    return (isinstance(supplied,list) and len(supplied)==len(refs)
            and all(isinstance(item,dict) and all(
                key not in item or item[key]==ref.get(key) for key in ("assetVersionId","sha256"))
                for item,ref in zip(supplied,refs)))


def _complete_submission(payload, sid, spec):
    """Only a complete 09 submission can be reformatted without the original context."""
    if not isinstance(payload,dict):
        return False
    for key in ("result","fields"):
        if set(payload)=={key} and isinstance(payload[key],dict):
            payload = payload[key]
    if payload.get("kind","draft")!="draft":
        return False
    if "changes" in payload or "fields" in payload:
        payload = _extract_draft_fields(payload)
    kind = spec["kind"]
    if kind=="notes" and not spec.get("legacy"):
        return _check_segment_prompt_content(payload,sid,True)
    if kind in ("notes","edits"):
        edits = [_maybe_parse_json(payload.get("notes",payload))] if kind=="notes" else payload.get("edits")
        return (isinstance(edits,list) and bool(edits) and len(edits)>=spec.get("minimum",1)
                and all(isinstance(e,dict) and all(isinstance(e.get(k),str) and e[k].strip()
                        for k in ("before","after")) and e["before"]!=e["after"]
                        and (not e.get("shotId") or e["shotId"] in spec.get("allowed",[])) for e in edits))
    if "segments" in payload:
        segments = _maybe_parse_json(payload["segments"])
        if isinstance(segments,list) and len(segments)==1 and isinstance(segments[0],dict):
            segments = {sid:segments[0]} if segments[0].get("id")==sid else {}
        if not isinstance(segments,dict) or set(segments)!={sid} or not isinstance(segments[sid],dict):
            return False
        payload = segments[sid]
    if not matching_references(payload,spec.get("refs")):
        return False
    if kind=="text":
        return isinstance(payload.get("txt"),str) and bool(payload["txt"].strip())
    if kind!="events":
        return False
    from .roleassembly import event_shape_error
    draft = _maybe_parse_json(payload.get("draft"))
    if not isinstance(draft,dict) or not all(_has_nonempty_value(draft.get(k)) for k in ("summary","soundscape")):
        return False
    events,uses = draft.get("events"),draft.get("uses")
    fixed = spec["identity"]
    return (not event_shape_error(events) and len(events)==spec["windows"] and bool(events)
            and all(_has_nonempty_value(e["action"]) for e in events) and isinstance(uses,list)
            and len(uses)==len(fixed) and all(isinstance(v,str) and (not v.strip())==identity
                                           for v,identity in zip(uses,fixed)))


def _check_segment_prompt_content(fields: dict, target_segment_id: str, notes_only: bool) -> bool:
    if notes_only:
        notes = fields.get("notes")
        return isinstance(notes, str) and bool(notes.strip())
    segments = _maybe_parse_json(fields.get("segments"))
    entry = None
    if isinstance(segments, dict):
        entry = segments.get(target_segment_id)
    elif isinstance(segments, list) and len(segments) == 1 and isinstance(segments[0], dict):
        if segments[0].get("id") == target_segment_id:
            entry = segments[0]
    if not isinstance(entry, dict):
        return False
    txt = entry.get("txt")
    return isinstance(txt, str) and bool(txt.strip())


def has_complete_content(
    payload: dict | list | None,
    *,
    kind: str,
    stage: str | None = None,
    purpose: str | None = None,
    dialogue: dict | None = None,
    bounded_judgment: bool = False,
    judgment_kind: str | None = None,
    image_assessment: dict | None = None,
    has_base: bool = False,
    batch_specs: list[dict] | None = None,
    target_segment_id: str | None = None,
    notes_only: bool = False,
    prompt_index: bool = False,
    writable: tuple[str, ...] = (),
) -> bool:
    """Return True only when the reply already contains complete substantive content."""
    if payload is None:
        return False
    if purpose == "image_assess" or image_assessment is not None:
        return _check_image_assess_content(payload, image_assessment)
    if not isinstance(payload, dict):
        return False
    if bounded_judgment:
        return _check_bounded_judgment_content(payload, judgment_kind)
    if kind == "review":
        return _check_review_content(payload)

    unwrapped = _unwrap_result_wrapper(payload)
    if dialogue:
        reply_val = _maybe_parse_json(unwrapped.get("reply"))
        reply_kind = unwrapped.get("kind")
        if reply_kind == "discussion" and not dialogue.get("forceDraft"):
            if isinstance(reply_val, dict):
                return any(_has_nonempty_value(v) for v in reply_val.values())
            return isinstance(reply_val, str) and bool(reply_val.strip())
        if dialogue.get("readOnly"):
            return isinstance(reply_val, str) and bool(reply_val.strip()) or (
                isinstance(reply_val, dict) and any(_has_nonempty_value(v) for v in reply_val.values())
            )
        # A report-directed script check can return a complete manuscript under
        # one misplaced outer key. Ambiguous siblings or incomplete scenes still
        # require the original writing context.
        if stage == "script" and (dialogue.get("repair") or {}).get("action") == "check" and len(unwrapped) == 1:
            nested = next(iter(unwrapped.values()))
            if isinstance(nested, dict) and set(nested).issubset(writable):
                scenes = nested.get("scenes")
                if isinstance(scenes, list) and scenes and all(
                    isinstance(scene, dict) and all(isinstance(scene.get(k), str) and scene[k].strip()
                                                    for k in ("id", "heading", "action")) for scene in scenes
                ):
                    return True
        fields = _extract_draft_fields(unwrapped, writable)
        if batch_specs is not None:
            return _check_plan_batch_content(fields, batch_specs)
        if target_segment_id is not None:
            return _check_segment_prompt_content(fields, target_segment_id, notes_only)
        return any(_has_nonempty_value(v) for v in fields.values())

    fields = _extract_draft_fields(unwrapped, writable)
    if not any(_has_nonempty_value(v) for v in fields.values()):
        return False
    if batch_specs is not None:
        return _check_plan_batch_content(fields, batch_specs)
    if target_segment_id is not None:
        return _check_segment_prompt_content(fields, target_segment_id, notes_only)
    if prompt_index:
        if notes_only:
            notes = fields.get("notes")
            return isinstance(notes, str) and bool(notes.strip())
        segs = fields.get("segments")
        if segs is not None:
            return isinstance(segs, list) and bool(segs) and all(isinstance(s, str) and s.strip() for s in segs)
        return any(_has_nonempty_value(v) for v in fields.values())
    if not has_base and stage in _CORE_CREATE_KEYS:
        required_keys = _CORE_CREATE_KEYS[stage]
        if not all(_has_nonempty_value(fields.get(k)) for k in required_keys):
            return False
    return True


def can_repair_format_only(
    previous_reply: Any,
    *,
    failure_origin: str,
    kind: str,
    stage: str | None = None,
    purpose: str | None = None,
    dialogue: dict | None = None,
    bounded_judgment: bool = False,
    judgment_kind: str | None = None,
    image_assessment: dict | None = None,
    has_base: bool = False,
    batch_specs: list[dict] | None = None,
    target_segment_id: str | None = None,
    notes_only: bool = False,
    prompt_index: bool = False,
    writable: tuple[str, ...] = (),
    submission: dict | None = None,
) -> bool:
    """Strict gate allowing background-free, image-free format repair only when safe."""
    if failure_origin not in FORMAT_FAILURE_ORIGINS:
        return False
    if submission and stage=="prompts" and target_segment_id and kind=="draft":
        from .intake import business_value
        parsed = business_value(previous_reply) if isinstance(previous_reply,str) else previous_reply
        return _complete_submission(parsed,target_segment_id,submission)
    allow_list = purpose == "image_assess" or image_assessment is not None
    parsed = extract_complete_json_value(previous_reply, allow_list=allow_list)
    if parsed is None:
        return False
    return has_complete_content(
        parsed,
        kind=kind,
        stage=stage,
        purpose=purpose,
        dialogue=dialogue,
        bounded_judgment=bounded_judgment,
        judgment_kind=judgment_kind,
        image_assessment=image_assessment,
        has_base=has_base,
        batch_specs=batch_specs,
        target_segment_id=target_segment_id,
        notes_only=notes_only,
        prompt_index=prompt_index,
        writable=writable,
    )


def build_format_only_prompt(
    contract_trailer: str,
    previous_reply: str | dict | list,
    problems: list[str],
    *,
    extra_note: str = "",
    patch_only: bool = False,
) -> str:
    """Build a standalone format-repair prompt without upstream manuscript or images."""
    head = (
        "只把上一轮完整回包整理成符合本次输出契约的完整修正版，"
        "逐项保留所有创作事实、判断结论与观察证据，严禁改写事实或凭空补写未在原回包中出现的观察或内容；"
        "保留未修改字段，不要只返回修改说明或局部补丁。"
    )
    if patch_only:
        head = (
            "按本次可改清单 editScope 补正原局部任务，只返回允许且实际改动的 shots 或 segments 行。"
            "上一轮回包仅供补正参考。去掉校验指出的越界行或无关字段，保留范围内可用的改动，"
            "无需回交只读段、未修改的行或整段原稿。"
        )
    sections = [head]
    if contract_trailer.strip():
        sections.append("===== 本次输出契约 =====\n" + contract_trailer.strip())
    if extra_note.strip():
        sections.append(extra_note.strip())
    reply_payload = previous_reply
    if not isinstance(previous_reply, str) and (previous_reply is not None or not patch_only):
        reply_payload = json.dumps(previous_reply, ensure_ascii=False)
    sections.append(
        json.dumps(dict(previousResponse=reply_payload, errors=list(problems)), ensure_ascii=False)
    )
    return "\n\n".join(sections)


def extract_repair_source(entries: list[dict]) -> tuple[str | None, list[str]]:
    """Read raw previousResponse and errors saved in retry_run's format_repair_source."""
    for entry in entries:
        if entry.get("role") != "format_repair_source" or not isinstance(entry.get("text"), str):
            continue
        lines = [line for line in entry["text"].splitlines() if line.strip()]
        for line in reversed(lines):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict) and "previousResponse" in data:
                errors = data.get("errors")
                return data["previousResponse"], errors if isinstance(errors, list) else []
    return None, []
