"""Write 08 plan one shooting segment at a time with system-owned IDs, ordering and checkpoints."""
import json
import re

from . import acting, contracts, corrections, decisions, productionnotes, formatrepair, prompts, shooting, shotrefs, timeline
from .db import connect, dumps, transaction
from .executors.base import ExecOutcome, ExecRequest
from .replyformat import bind_writing_reply, document_to_internal, scoped_changes
from .stages import WRITABLE, normalize
from .storage import canonical, sha256_bytes

VALID_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
PROP_KEY_RE = re.compile(r"[a-z][a-z0-9_-]*")
SHOT_TEXT_FIELDS = frozenset({
    "action", "attention", "camera", "continuation", "continuity", "cut", "dialogue", "direction",
    "gaze", "holdReason", "performance", "reaction", "sound", "text", "txtAnchor",
})
SHOT_EDIT_FIELDS = SHOT_TEXT_FIELDS | {"dialogueCues", "duration_ms", "propStates", "visibleRoles"}


class PlanErrors(ValueError):
    """Keep every failed or pending location and retain the text contract for old callers."""
    def __init__(self, issues, checks=None):
        self.checks = checks or {}
        self.issues = issues
        super().__init__("；".join(i["message"] for i in issues))


class PlanCheck:
    def __init__(self):
        self.issues = []
        self.pending_totals = set()
        self.inspected = set()

    def observe(self, shot, fields):
        self.inspected.update((shot, field) for field in fields)

    def add(self, message, *, segment=None, shot=None, field=None, status="error", **where):
        self.issues.append(dict(segment=segment, shot=shot, field=field, message=message, status=status, **where))

    def wait_for_time(self, sid):
        self.pending_totals.add(sid)

    def finish(self):
        for sid in sorted(self.pending_totals):
            self.add(f"{sid} 镜长合计待核，先核实本段缺失或无效的镜头时长", segment=sid,
                     field="duration_ms", status="pending")
        if self.issues:
            invalid = {(i["shot"], field) for i in self.issues if i["status"] == "error"
                       for field in (i.get("fields") or [i["field"]])}
            facts = {f"{shot}.{field}": (shot, field) not in invalid
                     for shot, field in sorted(self.inspected)}
            raise PlanErrors(self.issues, facts)


def shot_scope_errors(plan, segments, scope, *, anchors=()):
    """Validate the expert's exact write targets against the candidate."""
    shots = {row["id"]: row["segment"] for row in plan.get("shots", [])}
    named = {anchor for anchor in anchors if isinstance(anchor, str) and anchor in shots}
    if scope is None:
        return ["请为点名修改的镜头填写 shotFields，并列出可改字段"] if named else []
    if not isinstance(scope, dict) or not scope:
        return ["shotFields 须为镜号到可改字段数组的对象"]
    errors = []
    for sid, fields in scope.items():
        if sid not in shots or shots[sid] not in segments:
            errors.append(f"{sid}：shotFields 只能点名本轮拍摄段里的实际镜头")
            continue
        if not isinstance(fields, list) or not fields:
            errors.append(f"{sid}：shotFields 须列出每个镜头的可改内容字段")
            continue
        invalid = [str(k) for k in fields if not isinstance(k, str) or k not in SHOT_EDIT_FIELDS]
        if invalid:
            errors.append(f"{sid}：shotFields 须列出每个镜头的可改内容字段，不可改：" + "、".join(invalid))
    if named - scope.keys():
        errors.append("请为每个点名修改的镜头列出可改字段：" + "、".join(sorted(named - scope.keys())))
    return errors


def segment_scope_errors(plan, segments, scope):
    rows = {s["id"]: s for s in plan.get("segments", [])}
    standard = {"purpose", "strategy", "startState", "endState", "omit", "handoff", "referenceUse",
                "sound", "gridPrompt", "cells", "duration_ms"}
    structural = {"id", "order", "scene", "sceneId", "shots", "shotIds", "segment", "origin"}
    if not isinstance(scope, dict):
        return ["segmentFields 须按段号列出要改的段字段"]
    errors = []
    for sid, fields in scope.items():
        allowed = (standard | set(rows.get(sid, {}))) - structural
        invalid = [str(k) for k in fields if not isinstance(k, str) or k not in allowed] if isinstance(fields, list) else []
        if sid not in segments or not isinstance(fields, list) or not fields or invalid:
            why = "（不可改：" + "、".join(invalid) + "）" if invalid else ""
            errors.append(f"{sid} 须点名本轮拍摄段及其可改字段{why}：" + "、".join(sorted(allowed)))
    return errors


def patch_segment_fields(original, submitted, fields, *, check=None):
    sid = original["id"]
    findings = check or PlanCheck()
    matches = [s for s in submitted if isinstance(s, dict) and s.get("id") == sid] if isinstance(submitted, list) else []
    row = matches[0] if len(matches) == 1 else {}
    missing = [k for k in fields if k not in row]
    if missing:
        findings.add(f"{sid} 须提交点名的段字段：" + "、".join(missing), segment=sid, fields=missing)
    patch = {}
    for field in fields:
        if field not in row:
            continue
        expected = type(original[field]) if original.get(field) is not None else (list if field == "cells" else str)
        if type(row[field]) is not expected:
            findings.add(f"{sid} 的 {field} 格式无效", segment=sid, field=field)
        else:
            patch[field] = row[field]
    if len(patch) == len(fields) and all(original.get(f) == v for f, v in patch.items()):
        findings.add(f"{sid} 未收到点名段字段的实际修改", segment=sid, fields=fields)
    if check is None:
        findings.finish()
    return dict(original, **patch)


def estimated_retime(reason, shot_fields, segment_fields=None):
    """A duration-only order cannot demand fractional shots or use textual timing as evidence."""
    if not isinstance(shot_fields, dict) or not shot_fields or segment_fields:
        return False
    if any(fields != ["duration_ms"] for fields in shot_fields.values()):
        return False
    return bool(re.search(r"(?<![\d.])\d+\.\d*[1-9]\d*\s*(?:秒|s\b)|文字估时|按字数估|凭文字估", reason or "", re.I))


def duration_order_errors(plan, segment_fields, shot_fields, specs=None, segment_durations=None):
    """Reject impossible 08 duration repair orders before dispatching or retrying writers."""
    errors = []
    segs_by_id = {s["id"]: s for s in (plan.get("segments") or []) if isinstance(s, dict) and s.get("id")}
    specs_by_id = {s["id"]: s["duration_ms"] for s in (specs or []) if isinstance(s, dict) and s.get("id") and isinstance(s.get("duration_ms"), int)}
    shots_by_seg = {}
    for shot in plan.get("shots") or []:
        if isinstance(shot, dict) and shot.get("segment"):
            shots_by_seg.setdefault(shot["segment"], []).append(shot)

    if segment_durations:
        errors.append(f"专家不得改写已采用段长；由系统核对镜头加总与 {timeline.MAX_SEGMENT_MS}ms 硬上限")

    def seg_budget(sid):
        seg = segs_by_id.get(sid) or {}
        if isinstance(seg.get("duration_ms"), int) and timeline.MIN_SEGMENT_MS <= seg["duration_ms"] <= timeline.MAX_SEGMENT_MS:
            return seg["duration_ms"]
        if sid in specs_by_id:
            return specs_by_id[sid]
        shots = shots_by_seg.get(sid) or []
        if shots and all(isinstance(s.get("duration_ms"), int) for s in shots):
            return sum(s["duration_ms"] for s in shots)
        return None

    seg_fields = segment_fields or {}
    sh_fields = shot_fields or {}

    for sid, fields in seg_fields.items():
        if "duration_ms" not in (fields or []):
            continue
        seg = segs_by_id.get(sid) or {}
        budget = seg_budget(sid)
        if budget is not None and seg.get("duration_ms") == budget:
            errors.append(
                f"段 {sid} 总时长已为 {budget}ms，与剧本预算一致，无须补段总时长；"
                "如需调整镜内节奏，请在不突破剧本段总时长的前提下同时点名至少 2 个镜头重排（每镜 1000/2000/3000ms）"
            )

    timed_by_seg = {}
    for shot_id, fields in sh_fields.items():
        if "duration_ms" not in (fields or []):
            continue
        shot = next((s for s in (plan.get("shots") or []) if isinstance(s, dict) and s.get("id") == shot_id), None)
        if shot and shot.get("segment"):
            timed_by_seg.setdefault(shot["segment"], []).append(shot_id)

    for sid, timed in timed_by_seg.items():
        if len(timed) != 1:
            continue
        shots = shots_by_seg.get(sid) or []
        budget = seg_budget(sid)
        if (budget is not None and shots and all(isinstance(s.get("duration_ms"), int) for s in shots)
                and sum(s["duration_ms"] for s in shots) == budget):
            seg = segs_by_id.get(sid) or {}
            # Allow lone shot only when segment total itself is genuinely missing/mismatched and being backfilled.
            if "duration_ms" in (seg_fields.get(sid) or []) and seg.get("duration_ms") != budget:
                continue
            errors.append(
                f"段 {sid} 总时长锁定为 {budget}ms，仅点名单个镜头 {timed[0]} 无法在不改动邻镜的前提下调整时长；"
                "请同时点名至少 2 个镜头重排（每镜 1000/2000/3000ms，合计等于剧本预算）"
            )
    return errors


def ruling_scope_errors(plan, answer, specs=None):
    segments = answer.get("segments") or []
    if not isinstance(segments, list) or any(not isinstance(k, str) for k in segments):
        return ["请按本场实际段号填写 segments"]
    anchors = answer.get("anchors")
    scope = answer.get("shotFields")
    errors = shot_scope_errors(plan, segments, scope, anchors=anchors if isinstance(anchors, list) else ())
    scope = scope if isinstance(scope, dict) else {}
    required = answer.get("requiredShotFields", {})
    if not isinstance(required, dict) or any(
            not isinstance(scope.get(sid), list) or not isinstance(fields, list) or not fields
            or any(f not in scope[sid] for f in fields) for sid, fields in required.items()):
        errors.append("requiredShotFields 只能列出本场 shotFields 中确实必须改的字段")
    segment_fields = answer.get("segmentFields", {})
    errors.extend(segment_scope_errors(plan, segments, segment_fields))
    if not isinstance(segment_fields, dict):
        segment_fields = {}
    shot_segments = {s["segment"] for s in plan["shots"] if s["id"] in scope}
    partial = shot_segments | set(segment_fields)
    whole = answer.get("wholeSegments", [])
    if (not isinstance(whole, list) or any(not isinstance(sid, str) for sid in whole)
            or set(whole) & partial or set(whole) | partial != set(segments)):
        errors.append("每个返修段须点名镜头字段、段字段，或在确需整段重排时列入 wholeSegments")
    seg_durs = answer.get("segmentDurations")
    if seg_durs is not None and (not isinstance(seg_durs, dict) or any(sid not in segments for sid in seg_durs)):
        errors.append("segmentDurations 仅可填写本次返修 segments 内的段号与目标毫秒数")
    # Check only legible, in-scope time requests. An unrelated bad field cannot mask them.
    timed_segments = {k: v for k, v in segment_fields.items() if k in segments and isinstance(v, list)}
    local = {s["id"] for s in plan["shots"] if s["segment"] in segments}
    timed_shots = {k: v for k, v in scope.items() if k in local and isinstance(v, list)}
    errors.extend(duration_order_errors(plan, timed_segments, timed_shots, specs=specs, segment_durations=seg_durs))
    return errors


def order_segment_fields(db, decision, base):
    """Recover fields omitted by older multi-scene orders from the matching expert receipts."""
    order = db.execute("SELECT continuous_id,reason,detail FROM ai_decision WHERE id=? AND ref=? AND stage='plan'",
                       (decision, base)).fetchone()
    if not order:
        return {}
    detail = json.loads(order["detail"])
    if "segmentFields" in detail:
        return detail["segmentFields"]
    run = db.execute("SELECT cursor FROM continuous_run WHERE id=?", (order["continuous_id"],)).fetchone()
    fields = {}
    for key, receipt in (json.loads(run[0]).get("judgmentReceipts", {}) if run else {}).items():
        result = receipt.get("result") or {}
        if (f":{base}:scene:" in key and result.get("action") == "revise"
                and result.get("reason") and result["reason"] in order["reason"]):
            fields.update({sid: value for sid, value in (result.get("segmentFields") or {}).items()
                           if sid in detail.get("segments", [])})
    return fields


def duration_repair_scope(plan, segment_fields, shot_fields, specs):
    timed_segments = {sid for sid, fields in segment_fields.items() if "duration_ms" in fields}
    durations = {s["id"]: s["duration_ms"] for s in specs if s["id"] in timed_segments}
    if set(durations) != timed_segments:
        raise ValueError("段总时长返修缺少对应的拍摄段时长依据")
    segs_by_id = {s["id"]: s for s in (plan.get("segments") or []) if isinstance(s, dict) and s.get("id")}
    edits = dict(shot_fields or {})
    for sid, duration in durations.items():
        seg = segs_by_id.get(sid) or {}
        shots = [s for s in plan["shots"] if s["segment"] == sid]
        timed = [s["id"] for s in shots if "duration_ms" in edits.get(s["id"], [])]
        if seg.get("duration_ms") == duration:
            raise ValueError(f"段 {sid} 总时长已与剧本预算 {duration}ms 一致，无需补段总时长")
        # A lone shot cannot be retimed when its neighbours and the correct total are fixed;
        # only drop it when this segment genuinely needed its missing/mismatched total filled.
        if len(timed) == 1 and sum(s["duration_ms"] for s in shots) == duration:
            key = timed[0]
            edits[key] = [f for f in edits[key] if f != "duration_ms"]
            if not edits[key]:
                edits.pop(key)
    return durations, edits


def patch_shot_fields(shot_rows, edited_rows, scope, *, required=None, check=None, silent_roles=()):
    """Inspect every named field on a copy. A bad value is not a second, missing value."""
    findings = check or PlanCheck()
    current = {shot["id"]: shot for shot in shot_rows}
    patches, submitted, invalid = {}, {}, {}
    unchanged_valid_duration = set()
    if not isinstance(edited_rows, list):
        findings.add("须提交点名镜头的 shots 数组", field="shots")
        edited_rows = []
    for n, row in enumerate(edited_rows, 1):
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            findings.add(f"第 {n} 项镜头补丁须填写原镜号 id", field="id", row=n)
            continue
        if row["id"] in scope:
            submitted.setdefault(row["id"], []).append(row)

    for sid, rows in submitted.items():
        if sid not in current:
            findings.add(f"点名镜头不在本段：{sid}", shot=sid, field="id")
            continue
        segment = current[sid]["segment"]
        if len(rows) > 1:
            findings.add("点名镜头重复：" + sid, segment=segment, shot=sid, field="id")
            if "duration_ms" in scope[sid]:
                findings.wait_for_time(segment)
            continue
        row = rows[0]
        findings.observe(sid, [field for field in scope[sid] if field in row])
        patch = patches[sid] = {}
        invalid[sid] = set()
        for field in scope[sid]:
            if field not in row:
                continue
            value = row[field]
            expected = str if field in SHOT_TEXT_FIELDS else {
                "duration_ms": int, "propStates": dict, "visibleRoles": list, "dialogueCues": list,
            }[field]
            if (not isinstance(value, expected) or (field in ("action", "camera") and not value.strip())
                    or (field == "duration_ms" and (type(value) is not int or value not in (1000, 2000, 3000)))):
                findings.add(f"{sid} 的 {field} 格式无效", segment=segment, shot=sid, field=field)
                invalid[sid].add(field)
                if field == "duration_ms":
                    findings.wait_for_time(segment)
            elif value != current[sid].get(field):
                patch[field] = value
            elif field == "duration_ms":
                unchanged_valid_duration.add(sid)
        for n, cue in enumerate(patch.get("dialogueCues", []), 1):
            if isinstance(cue, dict) and str(cue.get("speaker") or "").strip().casefold() in silent_roles:
                findings.add(f"{sid} 第 {n} 句 · {cue['speaker']} 是项目设定中的无对白角色",
                             segment=segment, shot=sid, field="dialogueCues", line=n)

    # A joint retime may explicitly echo one unchanged duration in the same segment.
    retimed = {}
    for sid, patch in patches.items():
        if "duration_ms" in patch:
            retimed.setdefault(current[sid]["segment"], set()).add(sid)
    for sid in scope:
        if sid in submitted and sid not in patches:
            continue
        segment = current.get(sid, {}).get("segment")
        echo = sid in unchanged_valid_duration and (
            len(retimed.get(segment, ())) >= 2 or segment in findings.pending_totals)
        missing = [f for f in (required or {}).get(sid, ())
                   if f not in patches.get(sid, {}) and f not in invalid.get(sid, ())
                   and not (f == "duration_ms" and echo)]
        if missing:
            findings.add(f"{sid} 未收到必改字段的实际修改：" + "、".join(missing),
                         segment=segment, shot=sid, fields=missing)
        elif not (patches.get(sid) or invalid.get(sid) or scope[sid] == ["duration_ms"] and echo):
            findings.add("未收到点名镜头的实际修改：" + sid, segment=segment, shot=sid, fields=scope[sid])
    if check is None:
        findings.finish()
    return [dict(shot, **patches[shot["id"]]) if shot["id"] in patches else shot for shot in shot_rows]


def measurable_segments(board):
    """Read-only fallback for partial 08 checks. No inferred clock or changes to legacy windows."""
    from collections import Counter, defaultdict
    from .structure import rows
    segments, shots = rows(board.get("segments")), rows(board.get("shots"))
    segments_by_id = Counter(s["id"] for s in segments if isinstance(s.get("id"), str))
    counts = Counter(s["id"] for s in shots if isinstance(s.get("id"), str))
    by_segment = defaultdict(list)
    for shot in shots:
        if isinstance(shot.get("segment"), str):
            by_segment[shot["segment"]].append(shot)
    for sid, group in by_segment.items():
        if segments_by_id[sid] == 1 and all(
                isinstance(s.get("id"), str) and counts[s["id"]] == 1
                and type(s.get("duration_ms")) is int and s["duration_ms"] > 0 for s in group):
            yield dict(id=sid, duration_ms=sum(s["duration_ms"] for s in group))


def shooting_segments(script: dict | None) -> list[dict]:
    """Return validated shootingSegments in canonical script order, or [] if unavailable."""
    if not isinstance(script, dict):
        return []
    raw = script.get("shootingSegments")
    if not isinstance(raw, list) or not raw or any(not isinstance(s, dict) for s in raw):
        return []
    # The adopted array is the script's sequence. `order` may restart within
    # each scene and therefore cannot be used as a global sorting key.
    ordered = list(raw)
    ids = [s.get("id") for s in ordered]
    if any(not isinstance(sid, str) or not sid.strip() for sid in ids) or len(set(ids)) != len(ids):
        return []
    out = []
    for index, seg in enumerate(ordered, 1):
        dur = shooting.segment_duration_ms(seg)
        if type(dur) is not int or dur % timeline.SEGMENT_STEP_MS or not timeline.MIN_SEGMENT_MS <= dur <= timeline.MAX_SEGMENT_MS:
            return []
        out.append(dict(seg, id=seg["id"].strip(), order=index, duration_ms=dur))
    return out


def group_batches(segments: list[dict]) -> list[list[dict]]:
    """One persisted production unit and one model request per shooting segment."""
    return [[segment] for segment in segments]


def canonical_shot_id(seg_id: str, seg_order: int, local_index: int) -> str:
    prefix = seg_id if VALID_ID_RE.fullmatch(seg_id) else f"SEG{seg_order:02d}"
    return f"{prefix}_S{local_index:02d}"


def mentioned_plan_segments(plan: dict | None, text: str) -> list[str]:
    """Extract segment IDs explicitly referenced (by segment ID or shot ID) in text."""
    if not isinstance(plan, dict) or not text:
        return []
    seg_ids = [s["id"] for s in (plan.get("segments") or []) if isinstance(s, dict) and isinstance(s.get("id"), str)]
    shot_to_seg = {
        s["id"]: s["segment"]
        for s in (plan.get("shots") or [])
        if isinstance(s, dict) and isinstance(s.get("id"), str) and isinstance(s.get("segment"), str)
    }
    found = {
        sid for sid in seg_ids
        if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(sid) + r"(?![A-Za-z0-9_-])", text)
    }
    found.update(
        seg for sh, seg in shot_to_seg.items()
        if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(sh) + r"(?![A-Za-z0-9_-])", text)
    )
    return [sid for sid in seg_ids if sid in found]


def revision_locations(plan, text):
    """Separate explicit write targets from references, exclusions and quoted dialogue."""
    from .generationids import clauses
    from .segmentintake import _shot_ids
    if not isinstance(plan, dict) or not text:
        return [], set(), []
    selected, excluded, shots = set(), set(), []
    # An asset or tag in a format diagnostic is a noun, e.g. “G01：参考标签与上传顺序不符”.
    for part, skip in clauses(re.sub(r'参考(?=图|素材|编号|标签|音频|视频)', '', text)):
        (excluded if skip else selected).update(mentioned_plan_segments(plan, part))
        if not skip:
            shots.extend(_shot_ids(plan.get('shots', []), part))
    ordered = [s['id'] for s in plan.get('segments', []) if s.get('id') in selected]
    return ordered, excluded - selected, list(dict.fromkeys(shots))


def revision_plan_segments(plan, text):
    """Read-only context gathering continues to use mentioned_plan_segments."""
    return revision_locations(plan, text)[0]


def check_assembled_scope(base, updates, manifest):
    """A full batch or a retained reply may echo neighbours, never rewrite them."""
    selected = set(manifest["planSegments"])
    shot_fields = manifest.get("planShotFields") or {}
    segment_fields = manifest.get("planSegmentFields") or {}
    durations = manifest.get("planSegmentDurations") or {}
    bounded = ({s["segment"] for s in base["shots"] if s["id"] in shot_fields}
               | segment_fields.keys() | durations.keys())
    whole = selected - bounded
    if shot_fields:
        patch_shot_fields(base["shots"], updates.get("shots"), shot_fields, required=manifest.get("requiredShotFields"))
    for field, location in (("segments", "id"), ("shots", "segment")):
        records = updates.get(field)
        if not isinstance(records, list) or not all(isinstance(r, dict) and r.get(location) for r in records):
            raise ValueError("分镜整稿缺少本轮拍摄段或镜头")
        if selected - {r[location] for r in records}:
            raise ValueError("回包未覆盖点名分镜段")

        def protected(rows):
            result = []
            for r in rows:
                if r[location] in whole:
                    continue
                allowed = set(shot_fields.get(r["id"], ())) if field == "shots" else set(segment_fields.get(r["id"], ()))
                if field == "segments" and r["id"] in durations:
                    allowed.add("duration_ms")
                result.append({k: v for k, v in r.items() if k != "order" and k not in allowed})
            return result
        if protected(records) != protected(base[field]):
            raise ValueError("整稿回包改变了未点名的拍摄段、镜头或字段")
    # A changed shot count shifts global order numbers, never the order of existing segments.
    previous = [s["id"] for s in base["segments"]]
    known = set(previous)
    if [s["id"] for s in updates["segments"] if s["id"] in known] != previous:
        raise ValueError("分镜返修不能移动原拍摄段")
    for field in ("segments", "shots"):
        for order, item in enumerate(updates[field], 1):
            item["order"] = order


def _source_document(entry):
    text=entry['text']
    if text.startswith('工作台采用版本：'):
        text=text.partition('\n\n')[2]
    return json.loads(text)


def _extract_role_ids(entries: list[dict]) -> list[str]:
    roles: list[str] = []
    for e in entries:
        if e.get("role") == "adopted_characters":
            try:
                data = _source_document(e)
                for item in data.get("characters", []):
                    rid = item.get("id")
                    if isinstance(rid, str) and rid.strip() and rid not in roles:
                        roles.append(rid.strip())
            except Exception:
                pass
        elif e.get("role") == "role_states":
            try:
                data = _source_document(e)
                if isinstance(data, dict):
                    for key in data.keys():
                        if isinstance(key, str) and key.strip() and key not in roles:
                            roles.append(key.strip())
                elif isinstance(data, list):
                    for item in data:
                        rid = item.get("roleId") or item.get("role") or item.get("id") if isinstance(item, dict) else None
                        if isinstance(rid, str) and rid.strip() and rid not in roles:
                            roles.append(rid.strip())
            except Exception:
                pass
    return roles


def _extract_prop_ids(entries: list[dict]) -> list[str]:
    props: list[str] = []
    for e in entries:
        if e.get("role") == "adopted_asset_design":
            try:
                data = _source_document(e)
                for asset in data.get("assets", []):
                    if not isinstance(asset, dict):
                        continue
                    aid = asset.get("id")
                    if isinstance(aid, str) and PROP_KEY_RE.fullmatch(aid) and aid not in props:
                        props.append(aid)
            except Exception:
                pass
    return props


def _compact_handoff(saved_part: dict | None) -> dict | None:
    if not saved_part or not saved_part.get("shots"):
        return None
    seg = saved_part.get("segment") or {}
    last_shot = saved_part["shots"][-1]
    return dict(
        segmentId=seg.get("id"),
        lastShotId=last_shot.get("id"),
        action=last_shot.get("action"),
        camera=last_shot.get("camera"),
        continuity=last_shot.get("continuity"),
        visibleRoles=last_shot.get("visibleRoles", []),
        propStates=last_shot.get("propStates", {}),
    )


def freeze_inventory_scope(db, eid, inventory):
    """Store explicit bindings with this task so a resumed batch never reads a later selection."""
    from . import imagechoices

    bindings = {}
    shared = set()
    for row in db.execute("""
        WITH needs AS (SELECT id,adopted_version_id,scene_ids FROM asset_need
                       WHERE episode_id=? AND removed=0)
        SELECT adopted_version_id,scene_ids FROM needs WHERE adopted_version_id IS NOT NULL
        UNION SELECT c.version_id,n.scene_ids FROM needs n JOIN asset_need_candidate c ON c.need_id=n.id
        ORDER BY 1,2""", (eid,)):
        vid, scenes = row[0], json.loads(row[1])
        if scenes:
            bindings.setdefault(vid, {}).setdefault("sceneIds", []).extend(scenes)
        else:
            shared.add(vid)
    for rule in imagechoices.requirements(db, eid):
        vid = rule["versionId"]
        if rule.get("shotIds") or rule.get("targetSegments"):
            bindings.setdefault(vid, {}).update(shotIds=rule["shotIds"], segmentIds=rule["targetSegments"])
        else:
            shared.add(vid)
    return [dict(image, scope=bindings[image["id"]])
            if image["id"] in bindings and image["id"] not in shared else image for image in inventory]


def _batch_inventory(inventory, scenes, segments, base_plan):
    by_shot = {s["id"]: s["segment"] for s in (base_plan or {}).get("shots", [])}
    # A reference already in use here must remain available, even if the worksheet has a narrower scope.
    used = {r.get("imageId") for seg in (base_plan or {}).get("segments", []) if seg["id"] in segments
            for r in seg.get("referenceImages", []) if isinstance(r, dict)}
    used.update(s.get(field) for s in (base_plan or {}).get("shots", []) if s["segment"] in segments
                for field in ("startAssetId", "endAssetId"))
    visible = []
    for image in inventory:
        scope = image.get("scope") or {}
        bound_scenes = scope.get("sceneIds", [])
        targets = set(scope.get("segmentIds", []))
        targets.update(by_shot[s] for s in scope.get("shotIds", []) if s in by_shot)
        if (image["id"] in used or not (targets or bound_scenes)
                or (bound_scenes and (not scenes or scenes.intersection(bound_scenes)))
                or segments.intersection(targets)):
            visible.append({k: v for k, v in image.items() if k != "scope"})
    return visible


def _scoped_entries(
    entries: list[dict],
    script: dict,
    all_segments: list[dict],
    batch: list[dict],
    batch_index: int,
    total_batches: int,
    previous_handoff: dict | None,
    silent_roles: list[str],
    base_plan: dict | None,
    already_applied_decisions: list[str],
    already_applied_notes: list[str],
    remaining_decisions: list[str] | None,
    remaining_notes: list[str] | None,
) -> list[dict]:
    batch_ids = [s["id"] for s in batch]
    batch_id_set = set(batch_ids)
    batch_scenes = [s["sceneId"] for s in batch if isinstance(s.get("sceneId"), str) and s["sceneId"].strip()]
    batch_scene_set = set(batch_scenes)
    scenes = script.get("scenes") or []
    scene_order = [s.get("id") for s in scenes if isinstance(s, dict) and s.get("id")]
    neighbor_scenes: set[str] = set()
    for idx, sc_id in enumerate(scene_order):
        if sc_id in batch_scene_set:
            if idx > 0:
                neighbor_scenes.add(scene_order[idx - 1])
            if idx + 1 < len(scene_order):
                neighbor_scenes.add(scene_order[idx + 1])
    neighbor_scenes -= batch_scene_set

    script_slice = dict(
        episodeOutline=dict(
            scenes=[dict(id=s.get("id"), heading=s.get("heading", "")) for s in scenes if isinstance(s, dict)],
            segments=[dict(id=s["id"], order=s["order"], sceneId=s.get("sceneId"), duration_ms=s["duration_ms"]) for s in all_segments],
        ),
        neighborScenes=[
            dict(id=s.get("id"), heading=s.get("heading", ""), action=(s.get("action") or "")[:300])
            for s in scenes if isinstance(s, dict) and s.get("id") in neighbor_scenes
        ],
        scenes=[s for s in scenes if isinstance(s, dict) and s.get("id") in batch_scene_set],
        shootingSegments=batch,
    )

    if base_plan:
        # A named repair only needs the target scene, including its own connecting shots.
        script_slice.pop("neighborScenes",None)
        script_slice.pop("episodeOutline",None)
    result: list[dict] = []
    for e in productionnotes.scene_entries(entries,batch_scene_set):
        role = e.get("role")
        if role == "adopted_script":
            result.append(dict(e, text=dumps(script_slice)))
            continue
        if role == "plan_asset_inventory":
            inventory = _batch_inventory(_source_document(e), batch_scene_set, batch_id_set, base_plan)
            result.append(dict(e, text=dumps(inventory)))
            continue
        if role == "adopted_asset_design":
            try:
                design = _source_document(e)
                assets = design.get("assets", [])
                relevant = []
                for asset in assets:
                    if not isinstance(asset, dict):
                        continue
                    sids = asset.get("sceneIds") or []
                    if not sids or not batch_scene_set:
                        relevant.append(asset)
                    elif batch_scene_set.intersection(sids):
                        relevant.append(dict(asset, sceneIds=[sid for sid in sids if sid in batch_scene_set]))
                slim = dict(strategy=design.get("strategy"), assets=relevant)
                result.append(dict(e, text=dumps(slim)))
                continue
            except Exception:
                pass
        if role in ('adopted_characters','adopted_world'):
            field='characters' if role=='adopted_characters' else 'rules'
            try:
                doc=_source_document(e)
            except (ValueError,TypeError):
                # Older snapshots can store prose instead of a structured register.
                result.append(dict(e,text=e['text'][:1500]))
                continue
            ids={r for sc in script_slice['scenes'] for r in sc.get('characters',[]) if isinstance(r,str)}
            keep=[]
            for r in doc.get(field,[]):
                scenes=r.get('sceneIds') or []
                if scenes and batch_scene_set.isdisjoint(scenes):
                    continue
                if field=='characters' and ids and r.get('id') not in ids and r.get('name') not in ids:
                    continue
                if field=='rules' and not scenes:
                    r={k:r[k] for k in ('id','rule','choiceImpact') if k in r}
                keep.append(r)
            result.append(dict(e,text=dumps({field:keep})))
            continue
        if role == "base_version" and base_plan:
            base_segs = [s for s in base_plan.get("segments", []) if s.get("id") in batch_id_set]
            base_shots = [s for s in base_plan.get("shots", []) if s.get("segment") in batch_id_set]
            base_slice = dict(segments=base_segs, shots=base_shots)
            result.append(dict(e, name="本批原分镜.json", text=dumps(base_slice)))
            continue
        result.append(e)

    batch_spec = dict(
        batch=f"{batch_index}/{total_batches}",
        segmentIds=batch_ids,
        segments=[
            {k: s[k] for k in ("id", "order", "sceneId", "duration_ms", "action", "dialogue", "sound", "startState", "endState") if k in s}
            for s in batch
        ],
        allowedRoleIds=_extract_role_ids(entries),
        allowedPropIds=_extract_prop_ids(result),
        silentRoles=silent_roles,
        numberingRule="段号与段序由系统锁定。工作台按本段自动填写来源场号、全局镜号 id、全局镜序 order 与引用，模型只需按播放先后输出本批段内窗口和对应原句。",
    )
    if previous_handoff:
        batch_spec["previousHandoff"] = previous_handoff
    result.append(dict(role="plan_batch", name=f"batch-{batch_index:02d}.json", text=dumps(batch_spec)))
    return result


def _resolve_local_shot_ref(raw_ref, alias_map: dict, label: str) -> str:
    if raw_ref is None or raw_ref == "":
        return ""
    if isinstance(raw_ref, bool):
        raise ValueError(f"{label} 不能为布尔值")
    if isinstance(raw_ref, int):
        if raw_ref in alias_map:
            return alias_map[raw_ref]
        raise ValueError(f"{label} 索引 {raw_ref} 超出本段镜头数")
    text = str(raw_ref).strip()
    if not text:
        return ""
    if text in alias_map:
        return alias_map[text]
    if text.isdigit() and int(text) in alias_map:
        return alias_map[int(text)]
    raise ValueError(f"{label} 引用了本段不存在的镜头：{raw_ref}")


def _bind_segment_scene(spec, segment, shots):
    """Update only the new batch or its saved copy. Never rewrite an untouched base."""
    scene = spec.get("sceneId")
    if not isinstance(scene, str) or not scene.strip():
        return
    if "sceneId" in segment:
        segment["sceneId"] = scene
    for shot in shots:
        origin = shot.get("origin")
        if not isinstance(origin, dict):
            origin = dict(line=(spec.get("action") or "")[:60])
        shot["origin"] = dict(origin, scene=scene)


def normalize_and_validate_batch(
    fields: dict,
    batch_specs: list[dict],
    silent_roles: set[str],
    report_version_id: str | None = None,
    legacy_max_ms: int | None = None,
    legacy_base: dict | None = None,
) -> tuple[dict[str, dict], dict]:
    """System-owned ID/order assignment and strict per-batch validation.

    Returns (per_segment_records, batch_meta_fields).
    """
    spec_by_id = {s["id"]: s for s in batch_specs}
    batch_ids = [s["id"] for s in batch_specs]
    old_by_id = {}
    if legacy_base:
        # A legacy revision can update just one field and can echo unchanged rows.
        fields = dict(fields)
        for field, scope_key in (('segments', 'id'), ('shots', 'segment')):
            original = {row['id']: row for row in legacy_base[field]}
            if field == 'shots':
                old_by_id = original
                if field not in fields and any(seg.get('shots') for seg in fields['segments']):
                    continue
            rows = fields.get(field, legacy_base[field])
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError(f'{field} 须为本批段落的记录数组')
            if field == 'segments' and len(rows) == len(batch_ids) and all(not row.get('id') for row in rows):
                rows = [dict(row, id=sid) for row, sid in zip(rows, batch_ids)]
            if field == 'shots' and len(batch_ids) == 1:
                rows = [row if row.get('segment') else dict(row, segment=batch_ids[0]) for row in rows]
            if any(row.get(scope_key) not in spec_by_id and row != original.get(row.get('id')) for row in rows):
                raise ValueError('局部返修不能改动其他段')
            fields[field] = [row for row in rows if row.get(scope_key) in spec_by_id]

    checks = PlanCheck()
    raw_segments = fields.get("segments")
    if not isinstance(raw_segments, list) or not raw_segments:
        checks.add("本批须提供 segments 数组，覆盖本批全部段号：" + "、".join(batch_ids), field="segments")
        raw_segments = []

    # Match segments by id first, or positionally if exact length and ids omitted.
    matched_segs: dict[str, dict] = {}
    nested_shots: dict[str, list[dict]] = {}
    if len(raw_segments) == len(batch_specs) and all(isinstance(s, dict) and not s.get("id") for s in raw_segments):
        pairs = list(zip(batch_specs, raw_segments))
    else:
        pairs = []
        for pos, item in enumerate(raw_segments, 1):
            if not isinstance(item, dict):
                checks.add(f"segments 每项须为对象，第 {pos} 项无法定位", field="segments", row=pos)
                continue
            sid = item.get("id")
            if not isinstance(sid, str) or sid.strip() not in spec_by_id:
                checks.add(f"segments 包含不属于本批的段号：{sid}（本批应为 {'、'.join(batch_ids)}）",
                           field="id", row=pos)
                continue
            sid = sid.strip()
            if sid in matched_segs:
                checks.add(f"segments 段号重复：{sid}", segment=sid, field="id", row=pos)
                matched_segs[sid] = None
                continue
            matched_segs[sid] = item
        pairs = [(spec_by_id[k], item) for k, item in matched_segs.items() if item is not None]
        if raw_segments and set(matched_segs) != set(batch_ids):
            missing = [sid for sid in batch_ids if sid not in matched_segs]
            checks.add("本批 segments 缺少段号：" + "、".join(missing), field="segments", missing=missing)

    ordered_seg_raw: dict[str, dict] = {}
    for spec, raw_seg in pairs:
        seg_copy = dict(raw_seg)
        embedded = seg_copy.pop("shots", None)
        if isinstance(embedded, list) and embedded:
            nested_shots[spec["id"]] = embedded
        ordered_seg_raw[spec["id"]] = seg_copy

    raw_shots = fields.get("shots")
    shots_by_seg: dict[str, list[dict]] = {sid: [] for sid in batch_ids}
    if isinstance(raw_shots, list) and raw_shots:
        for pos, item in enumerate(raw_shots, 1):
            if not isinstance(item, dict):
                checks.add(f"shots 每项须为对象，第 {pos} 项无法定位", field="shots", row=pos)
                checks.pending_totals.update(batch_ids)
                continue
            sid = item.get("segment")
            if (not isinstance(sid, str) or not sid.strip()) and len(batch_ids) == 1:
                sid = batch_ids[0]
            elif isinstance(sid, str):
                sid = sid.strip()
            if not isinstance(sid, str) or sid not in shots_by_seg:
                checks.add(f"镜头所属段号不属于本批：{sid}（本批应为 {'、'.join(batch_ids)}）",
                           field="segment", row=pos)
                continue
            shots_by_seg[sid].append(dict(item))
    elif nested_shots:
        for sid in batch_ids:
            for pos, item in enumerate(nested_shots.get(sid, []), 1):
                if isinstance(item, dict):
                    shots_by_seg[sid].append(dict(item))
                else:
                    checks.add(f"{sid} 第 {pos} 镜须为对象", segment=sid, field="shots", row=pos)
                    checks.wait_for_time(sid)
    else:
        checks.add("本批缺少 shots 镜头数组", field="shots")

    normalized_segments: list[dict] = []
    normalized_shots: list[dict] = []
    per_segment: dict[str, dict] = {}
    batch_alias_map: dict[str, str] = {}

    for spec in batch_specs:
        sid = spec["id"]
        seg_order = spec["order"]
        raw_seg = ordered_seg_raw.get(sid, {})
        seg_shots = shots_by_seg[sid]
        if not seg_shots:
            if raw_shots or nested_shots:
                checks.add(f"{sid} 缺少镜头", segment=sid, field="shots")
            checks.wait_for_time(sid)

        strategy = raw_seg.get("strategy") or "flex"
        if strategy not in ("flex", "grid"):
            checks.add(f"{sid} 的 strategy 须为 flex 或 grid", segment=sid, field="strategy")

        seg_out = dict(raw_seg)
        # System owns segment id and global order.
        seg_out["id"] = sid
        seg_out["order"] = seg_order
        seg_out["strategy"] = strategy

        alias_map: dict = {}
        clean_shots: list[dict] = []
        inherited = sorted((s for s in old_by_id.values() if s['segment'] == sid), key=lambda s: s['order'])
        same_positions = len(inherited) == len(seg_shots) and all(not s.get('id') for s in seg_shots)
        for local_idx, raw_shot in enumerate(seg_shots, 1):
            sys_id = canonical_shot_id(sid, seg_order, local_idx)
            old_shot = inherited[local_idx-1] if same_positions else old_by_id.get(str(raw_shot.get('id')))
            if old_shot and old_shot['segment'] == sid:
                sys_id = old_shot['id']
            alias_map[local_idx] = sys_id
            alias_map[str(local_idx)] = sys_id
            alias_map[sys_id] = sys_id
            raw_id = raw_shot.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                raw_key = raw_id.strip()
                alias_map.setdefault(raw_key, sys_id)
                batch_alias_map.setdefault(raw_key, sys_id)
            alias_map.setdefault(f"S{local_idx:02d}", sys_id)
            alias_map.setdefault(f"S{local_idx}", sys_id)

            shot = dict(raw_shot)
            # System owns shot id, segment, order and rhythmShot derivation.
            shot["id"] = sys_id
            shot["segment"] = sid
            shot["order"] = local_idx
            shot.pop("rhythmShot", None)

            checks.observe(sys_id, ("duration_ms", "action", "camera", "visibleRoles", "propStates", "dialogueCues"))
            dur = shot.get("duration_ms")
            inherited_duration = old_shot and old_shot['segment'] == sid and dur == old_shot['duration_ms']
            if type(dur) is not int or dur <= 0 or (dur not in (1000, 2000, 3000) and not inherited_duration):
                checks.add(f"{sys_id} 观看窗口须为 1000、2000 或 3000 毫秒整数，当前为 {dur!r}",
                           segment=sid, shot=sys_id, field="duration_ms")
                checks.wait_for_time(sid)

            if not isinstance(shot.get("action"), str) or not shot["action"].strip():
                checks.add(f"{sys_id} 缺少 action 动作说明", segment=sid, shot=sys_id, field="action")
            if not isinstance(shot.get("camera"), str) or not shot["camera"].strip():
                checks.add(f"{sys_id} 缺少 camera 构图或机位说明", segment=sid, shot=sys_id, field="camera")

            roles = shot.get("visibleRoles")
            if not isinstance(roles, list):
                checks.add(f"{sys_id} 缺少 visibleRoles 数组（空镜填 []）", segment=sid, shot=sys_id, field="visibleRoles")
            props = shot.get("propStates")
            if not isinstance(props, dict):
                checks.add(f"{sys_id} 缺少 propStates 对象（无道具填 {{}}）", segment=sid, shot=sys_id, field="propStates")

            clean_shots.append(shot)

        _bind_segment_scene(spec, seg_out, clean_shots)
        # Second pass: resolve intra-segment throughShot references & validate silentRoles.
        for shot in clean_shots:
            cues = shot.get("dialogueCues")
            if cues is None:
                continue
            if not isinstance(cues, list):
                checks.add(f"{shot['id']} 的 dialogueCues 须为数组", segment=sid, shot=shot["id"], field="dialogueCues")
                continue
            fixed_cues = []
            for number, cue in enumerate(cues, 1):
                where = dict(segment=sid, shot=shot["id"], field="dialogueCues", line=number)
                if not isinstance(cue, dict):
                    checks.add(f"{shot['id']} 的 dialogueCues 第 {number} 项须为对象", **where)
                    continue
                c = dict(cue)
                raw_through = c.pop("throughShotIndex", None)
                if raw_through is None:
                    raw_through = c.get("throughShot")
                if raw_through is not None and raw_through != "":
                    try:
                        c["throughShot"] = _resolve_local_shot_ref(raw_through, alias_map, f"{shot['id']} throughShot 第 {number} 句")
                    except ValueError as exc:
                        checks.add(str(exc), **where)
                else:
                    c.pop("throughShot", None)
                speaker = str(c.get("speaker") or "").strip().casefold()
                if speaker and speaker in silent_roles:
                    checks.add(f"{shot['id']} 第 {number} 句 · {c.get('speaker')} 是项目设定中的无对白角色", **where)
                fixed_cues.append(c)
            shot["dialogueCues"] = fixed_cues

        # Resolve grid cells shotIndex / shotId -> exact system shot ID.
        if strategy == "grid":
            cells = seg_out.get("cells")
            if not isinstance(cells, list) or len(cells) != 9:
                checks.add(f"{sid} 为 grid 段，须提供 9 项 cells", segment=sid, field="cells")
                cells = cells if isinstance(cells, list) else []
            if not isinstance(seg_out.get("gridPrompt"), str) or not seg_out["gridPrompt"].strip():
                checks.add(f"{sid} 为 grid 段，须提供非空 gridPrompt", segment=sid, field="gridPrompt")
            fixed_cells = []
            for idx, cell in enumerate(cells, 1):
                if not isinstance(cell, dict):
                    checks.add(f"{sid} 第 {idx} 格须为对象", segment=sid, field="cells", cell=idx)
                    continue
                c = dict(cell)
                raw_ref = c.pop("shotIndex", None)
                if raw_ref is None:
                    raw_ref = c.get("shotId")
                try:
                    c["shotId"] = _resolve_local_shot_ref(raw_ref, alias_map, f"{sid} 九宫格第 {idx} 格")
                except ValueError as exc:
                    checks.add(str(exc), segment=sid, field="shotId", cell=idx)
                if not isinstance(c.get("visual"), str) or not c["visual"].strip():
                    checks.add(f"{sid} 九宫格第 {idx} 格缺少 visual 画面描述", segment=sid, field="visual", cell=idx)
                fixed_cells.append(c)
            seg_out["cells"] = fixed_cells

        if sid in checks.pending_totals:
            # The clock and rhythm table need reliable windows. Check other segments independently.
            continue
        total_ms = sum(s["duration_ms"] for s in clean_shots)
        if total_ms > timeline.MAX_SEGMENT_MS:
            checks.add(f"{sid} 段内窗口合计 {total_ms}ms，超过 15 秒，须在动作完成处拆段",
                       segment=sid, field="duration_ms")
        elif legacy_max_ms is not None:
            if not timeline.MIN_SEGMENT_MS <= total_ms <= legacy_max_ms:
                checks.add(f"{sid} 段内窗口合计 {total_ms}ms，超出本集拍摄段时长范围", segment=sid, field="duration_ms")
        elif total_ms != spec["duration_ms"]:
            checks.add(f"{sid} 段内窗口合计 {total_ms}ms，与剧本拍摄预算 {spec['duration_ms']}ms 不一致",
                       segment=sid, field="duration_ms")

        normalized_segments.append(seg_out)
        normalized_shots.extend(clean_shots)
        per_segment[sid] = dict(segment=seg_out, shots=clean_shots)
        unit = dict(segments=[seg_out], shots=clean_shots)
        for message in acting.report(unit)["errors"]:
            checks.add(message, segment=sid, field="dialogueCues")
        if all(isinstance(s.get("visibleRoles"), list) and isinstance(s.get("propStates"), dict)
               and isinstance(s.get("action"), str) and isinstance(s.get("camera"), str) for s in clean_shots):
            try:
                shotrefs.board_rows(unit)
            except (ValueError, KeyError, TypeError) as exc:
                checks.add(str(exc), segment=sid, field="shots")
    checks.finish()

    # Keep the strict whole-batch checks, including ID collisions and original-order checks.
    mini_plan = dict(segments=normalized_segments, shots=normalized_shots)
    problems = [p["problem"] if not p["segment"] else f"{p['segment']}：{p['problem']}" for p in timeline.check(mini_plan)]
    if legacy_max_ms is None:
        problems.extend(shooting.writing_problems("plan", mini_plan, {"shootingSegments": batch_specs}))
    if problems:
        raise ValueError("；".join(dict.fromkeys(problems)))

    # Normalize optional meta fields and rewrite any raw local shot IDs to canonical IDs.
    meta: dict = {}
    if isinstance(fields.get("notes"), str) and fields["notes"].strip():
        meta["notes"] = fields["notes"].strip()
    if isinstance(fields.get("supplements"), list) and fields["supplements"]:
        meta["supplements"] = fields["supplements"]
    if isinstance(fields.get("decisionNotes"), list) and fields["decisionNotes"]:
        decision_aliases = {k: v for k, v in batch_alias_map.items() if k not in spec_by_id}
        fixed_decisions = []
        for note in fields["decisionNotes"]:
            if not isinstance(note, dict):
                continue
            item = dict(note)
            points = item.get("additionalEvidence", [])
            if not isinstance(points, list) or any(not isinstance(p, dict) for p in points):
                continue
            if "where" in item:
                item["where"] = _decision_location(item["where"], decision_aliases)
            if points:
                item["additionalEvidence"] = [dict(p, where=_decision_location(p.get("where"), decision_aliases))
                                              for p in points]
            fixed_decisions.append(item)
        meta["decisionNotes"] = fixed_decisions
    if isinstance(fields.get("productionNoteResponses"), list) and fields["productionNoteResponses"]:
        fixed_responses = []
        for resp in fields["productionNoteResponses"]:
            if not isinstance(resp, dict) or not isinstance(resp.get("id"),str):
                continue
            item = dict(resp)
            if report_version_id:
                item["reportVersionId"] = report_version_id
            if item.get("owner") == "acting":
                item["owner"] = "plan"
            if item.get("status") == "applied":
                item["owner"] = "plan"
            if isinstance(item.get("whereIds"), list):
                if any(not isinstance(w,str) for w in item["whereIds"]):continue
                item["whereIds"] = list(dict.fromkeys(
                    batch_alias_map[w] if isinstance(w, str) and w in batch_alias_map and w not in spec_by_id else w
                    for w in item["whereIds"]
                ))
            if isinstance(item.get("where"), str) and item["where"] in batch_alias_map and item["where"] not in spec_by_id:
                item["where"] = batch_alias_map[item["where"]]
            # Outside-batch evidence may refer to unchanged segments. Preserve it;
            # substituting the current batch invents an implementation location.
            # Invalid locations remain subject to the normal full-plan checks.
            fixed_responses.append(item)
        meta["productionNoteResponses"] = fixed_responses

    return per_segment, meta


def _decision_location(where, aliases):
    if isinstance(where, str):
        return aliases.get(where, where)
    if isinstance(where, list) and where and all(isinstance(w, str) and w.strip() for w in where):
        return "、".join(dict.fromkeys(aliases.get(w, w) for w in where))
    return where


def _merge_decision_notes(all_notes: list[dict]) -> list[dict]:
    applied_codes = {n.get("decision") for n in all_notes if isinstance(n, dict) and n.get("status") == "applied"}
    merged: list[dict] = []
    groups = {}
    seen_na: set[str] = set()
    for note in all_notes:
        if not isinstance(note, dict):
            continue
        code = note.get("decision")
        if note.get("status") == "applied":
            # Saved batches from older versions may still contain a list of locations.
            primary = dict(where=_decision_location(note.get("where"), {}), quote=note.get("quote"))
            if code not in groups:
                record = dict(note, **primary)
                record.pop("additionalEvidence", None)
                groups[code] = record
                merged.append(record)
            record = groups[code]
            first = dict(where=record["where"], quote=record["quote"])
            for point in [primary, *(note.get("additionalEvidence") or [])]:
                if point != first and point not in record.get("additionalEvidence", []):
                    record.setdefault("additionalEvidence", []).append(point)
        elif code not in applied_codes:
            if code not in seen_na:
                seen_na.add(code)
                merged.append(note)
    return merged


def _merge_production_note_responses(all_responses: list[dict]) -> list[dict]:
    from .productionnotes import merge_segment_responses
    from .noteitems import distinct
    return merge_segment_responses(distinct(all_responses))


def _replace_revised_records(previous: list[dict], submitted: list[dict], key: str) -> list[dict]:
    """Replace a named record, including its status and evidence, not just its location.

    Only current batches may be unioned. Mixing prior-version records into that
    union resurrects removed locations/quotes and can override a new status.
    Omitted records remain untouched, matching the local-revision contract.
    """
    if key == "id":
        from . import noteitems
        rows = list(previous)
        for item in submitted:
            if isinstance(item,dict) and isinstance(item.get("id"),str):
                old = noteitems.target(rows,item,{},'plan')
                matches = [r for r in rows if isinstance(r,dict) and r.get('id')==item['id']
                           and r.get('reportVersionId')==item.get('reportVersionId')]
                if not old and len(matches)==1 and matches[0].get('owner')=='plan' and item.get('status')=='reassign':
                    old=matches[0]
                rows = [r for r in rows if r is not old] + [item]
        return noteitems.distinct(rows)
    replaced = {item[key] for item in submitted if isinstance(item, dict) and isinstance(item.get(key), str)}
    return [item for item in previous if not isinstance(item, dict) or item.get(key) not in replaced] + submitted


def assemble_full_plan(all_segments: list[dict], saved_by_seg: dict[str, dict], base_plan: dict | None = None) -> dict:
    """Assemble full plan in exact script shootingSegments order with system-owned global orders."""
    base_segs = {s["id"]: dict(s) for s in (base_plan or {}).get("segments", []) if isinstance(s, dict) and s.get("id")}
    base_shots_by_seg: dict[str, list[dict]] = {}
    for shot in sorted((base_plan or {}).get("shots", []), key=lambda s: s.get("order", 0)):
        if isinstance(shot, dict) and shot.get("segment"):
            base_shots_by_seg.setdefault(shot["segment"], []).append(dict(shot))

    segments_out: list[dict] = []
    shots_out: list[dict] = []
    notes_list: list[str] = []
    supplements_out: list = []
    decisions_out: list[dict] = []
    prod_notes_out: list[dict] = []

    if base_plan:
        if isinstance(base_plan.get("notes"), str) and base_plan["notes"].strip():
            notes_list.append(base_plan["notes"].strip())
        for item in base_plan.get("supplements") or []:
            if item not in supplements_out:
                supplements_out.append(item)

    global_shot_order = 0
    seen_shot_ids: set[str] = set()
    for seg_order, spec in enumerate(all_segments, 1):
        sid = spec["id"]
        saved = saved_by_seg.get(sid)
        if saved:
            seg_obj = dict(saved["segment"], id=sid, order=seg_order)
            seg_shots = [dict(s) for s in saved["shots"]]
            _bind_segment_scene(spec, seg_obj, seg_shots)
            meta = saved.get("meta") or {}
            if meta.get("notes") and meta["notes"] not in notes_list:
                notes_list.append(meta["notes"])
            for item in meta.get("supplements") or []:
                if item not in supplements_out:
                    supplements_out.append(item)
            decisions_out.extend(meta.get("decisionNotes") or [])
            prod_notes_out.extend(meta.get("productionNoteResponses") or [])
        else:
            if sid not in base_segs or not base_shots_by_seg.get(sid):
                raise ValueError(f"缺少段 {sid} 的分镜结果")
            seg_obj = dict(base_segs[sid], id=sid, order=seg_order)
            seg_shots = [dict(s) for s in base_shots_by_seg[sid]]

        segments_out.append(seg_obj)
        for local_idx, shot in enumerate(seg_shots, 1):
            global_shot_order += 1
            shot["segment"] = sid
            shot["order"] = global_shot_order
            # Guard against any legacy base shot ID colliding with newly generated IDs.
            if shot["id"] in seen_shot_ids:
                shot["id"] = canonical_shot_id(sid, seg_order, local_idx)
            seen_shot_ids.add(shot["id"])
            shots_out.append(shot)

    fields: dict = dict(segments=segments_out, shots=shots_out)
    if notes_list:
        fields["notes"] = "\n".join(notes_list)
    if supplements_out:
        fields["supplements"] = supplements_out
    for field, key, submitted in (
        ("decisionNotes", "decision", _merge_decision_notes(decisions_out)),
        ("productionNoteResponses", "id", _merge_production_note_responses(prod_notes_out)),
    ):
        records = _replace_revised_records((base_plan or {}).get(field) or [], submitted, key)
        if records:
            fields[field] = records
    return fields


def write_plan_segments(wb, run, task, manifest, entries):
    """Write 08 plan one shooting segment at a time with system-assigned IDs and per-segment checkpoints."""
    rid, tid = run["id"], task["id"]
    basis = sha256_bytes(canonical([(e["role"], e["name"], e["sha256"]) for e in entries]))
    with connect(wb.db_path) as db:
        script = wb._adopted_content(db, task["episode_id"], "script") or {}
        ep = wb._episode_in(db, task["episode_id"])
        production = json.loads(db.execute("SELECT production FROM project WHERE id=?", (ep["project_id"],)).fetchone()[0])
        base_plan = json.loads(db.execute("SELECT content FROM version WHERE id=?", (run["base_version_id"],)).fetchone()[0]) if run["base_version_id"] else None
        scope = manifest.get("planSegments")
        if base_plan and base_plan.get("shots") and not scope:
            scope=revision_plan_segments(base_plan, task['goal'])
            if not scope:
                raise ValueError("已有分镜须先定位本次修改的拍摄段")
        all_segments = shooting_segments(script)
        legacy_max_ms = None
        if scope and not all_segments:
            if script.get('shootingSegments') or not base_plan:
                return wb._finish(rid, "failed", reason="局部修订找不到有效的拍摄段依据")
            # Older episodes recorded their first segment list in the adopted board.
            spec = json.loads(db.execute("SELECT spec FROM kickoff WHERE episode_id=?", (task['episode_id'],)).fetchone()[0])
            legacy_max_ms = int(spec.get('segmentMaxSeconds', 15)) * 1000
            shots = {s['id']: s for s in base_plan['shots']}
            for order, seg in enumerate(timeline.layout(base_plan)['segments'], 1):
                scenes = {(shots[sid].get('origin') or {}).get('scene') for sid in seg['shots']}
                all_segments.append(dict(id=seg['id'], order=order, duration_ms=seg['duration_ms'],
                                         sceneId=next(iter(scenes)) if len(scenes)==1 else None))
    if not all_segments:
        return None  # Caller falls back to standard single-call flow.

    if scope:
        all_id_set = {s["id"] for s in all_segments}
        if set(scope) - all_id_set:
            raise ValueError("局部修订段不属于当前剧本拍摄段落")
        target_segments = [s for s in all_segments if s["id"] in set(scope)]
    else:
        target_segments = list(all_segments)

    shot_fields = manifest.get("planShotFields")
    required_fields = manifest.get("requiredShotFields", {})
    segment_fields = manifest.get("planSegmentFields", {})
    segment_durations = manifest.get("planSegmentDurations") or {}
    if segment_durations:
        base_segs_map = {s["id"]: s for s in ((base_plan or {}).get("segments") or []) if isinstance(s, dict) and s.get("id")}
        for sid, val in segment_durations.items():
            if not isinstance(val, int) or isinstance(val, bool) or val > timeline.MAX_SEGMENT_MS or val < timeline.MIN_SEGMENT_MS or val % timeline.SEGMENT_STEP_MS:
                raise ValueError(f"段 {sid} 目标时长 {val}ms 超出单段 5–15 秒整秒上限")
        target_segments = [dict(s, duration_ms=segment_durations[s["id"]]) if s["id"] in segment_durations else s for s in target_segments]
        basis = sha256_bytes(canonical([basis, segment_durations]))
    elif base_plan:
        base_segs_map = {s["id"]: s for s in (base_plan.get("segments") or []) if isinstance(s, dict) and s.get("id")}
        preserved_targets = []
        for s in target_segments:
            bseg = base_segs_map.get(s["id"]) or {}
            bdur = bseg.get("duration_ms")
            bshots = [sh for sh in base_plan.get("shots", []) if sh.get("segment") == s["id"]]
            if (isinstance(bdur, int) and not isinstance(bdur, bool)
                    and timeline.MIN_SEGMENT_MS <= bdur <= timeline.MAX_SEGMENT_MS
                    and bdur % timeline.SEGMENT_STEP_MS == 0
                    and bshots and sum(sh.get("duration_ms", 0) for sh in bshots) == bdur):
                preserved_targets.append(dict(s, duration_ms=bdur))
            else:
                preserved_targets.append(s)
        target_segments = preserved_targets
    errors = segment_scope_errors(base_plan or {}, scope or [], segment_fields)
    if errors:
        raise ValueError("；".join(errors))
    writer_fields = {sid: [f for f in fields if f != "duration_ms"] for sid, fields in segment_fields.items()
                     if any(f != "duration_ms" for f in fields)}
    if writer_fields:
        basis = sha256_bytes(canonical([basis, segment_fields]))
    durations, effective_shots = duration_repair_scope(base_plan or {},segment_fields,shot_fields,all_segments)
    shot_scopes = {}
    if shot_fields is not None:
        errors = shot_scope_errors(base_plan or {}, scope or [], shot_fields)
        if errors:
            return wb._finish(rid, "failed", reason="分镜返修范围无效", diagnostic="；".join(errors))
        for shot in base_plan["shots"]:
            if shot["id"] in effective_shots:
                shot_scopes.setdefault(shot["segment"], {})[shot["id"]] = effective_shots[shot["id"]]
        basis = sha256_bytes(canonical([basis, shot_fields]))
        if required_fields:
            basis = sha256_bytes(canonical([basis, required_fields]))

    batches = group_batches(target_segments)
    silent_roles_list = list(production.get("silentRoles") or [])
    silent_roles = {str(name).strip().casefold() for name in silent_roles_list if str(name).strip()}
    values = {e["role"]: e for e in entries}
    decision_specs = json.loads(values["director_decisions"]["text"]) if "director_decisions" in values else []
    decision_specs = [d for d in decision_specs if isinstance(d, dict) and d.get("code")]
    report_entry = values.get("production_note_assignments")
    report_info = json.loads(report_entry["text"]) if report_entry else {}
    report_version_id = report_info.get("reportVersionId")
    saved_by_seg: dict[str, dict] = {}
    outcome = ExecOutcome(ok=True)
    seg_index_map = {s["id"]: idx for idx, s in enumerate(all_segments)}

    for batch_num, batch in enumerate(batches, 1):
        batch_ids = [s["id"] for s in batch]
        batch_label = batch_ids[0] if len(batch_ids) == 1 else f"{batch_ids[0]}-{batch_ids[-1]}"
        with transaction(wb.db_path) as db:
            if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                return []
            db.execute(
                "INSERT OR REPLACE INTO prompt_segment_progress VALUES(?,?,?,?)",
                (rid, basis, batch_label, len(target_segments)),
            )
            prior_rows = {
                r[0]: json.loads(r[1])
                for r in db.execute(
                    "SELECT segment,fields FROM prompt_segment_result WHERE task_id=? AND basis=?",
                    (tid, basis),
                ).fetchall()
            }
            if batch_label in durations:
                record = prior_rows.get(batch_label)
                if record is None and batch_label not in shot_scopes and batch_label not in writer_fields:
                    record = dict(segment=next(s for s in base_plan["segments"] if s["id"]==batch_label),
                                  shots=[s for s in base_plan["shots"] if s["segment"]==batch_label])
                if record and (batch_label not in prior_rows or record["segment"].get("duration_ms") != durations[batch_label]):
                    record["segment"] = dict(record["segment"],duration_ms=durations[batch_label])
                    db.execute("INSERT INTO prompt_segment_result VALUES(?,?,?,?) ON CONFLICT(task_id,basis,segment) DO UPDATE SET fields=excluded.fields",
                               (tid,basis,batch_label,dumps(record)))
                if record:
                    prior_rows[batch_label] = record
        if all(sid in prior_rows for sid in batch_ids):
            for sid in batch_ids:
                saved_by_seg[sid] = prior_rows[sid]
            continue

        # Only ask the LLM for unsaved segments in this batch (supports partial reuse).
        unsaved_batch = [s for s in batch if s["id"] not in prior_rows]
        editable_shots = shot_scopes.get(batch_ids[0])
        editable_segment = writer_fields.get(batch_ids[0])
        writable = (["shots"] if editable_shots else []) + (["segments"] if editable_segment else [])
        for sid in batch_ids:
            if sid in prior_rows:
                saved_by_seg[sid] = prior_rows[sid]

        first_idx = seg_index_map[unsaved_batch[0]["id"]]
        prev_part = None
        if first_idx > 0 and (not scope or (unsaved_batch[0].get("sceneId") and
                all_segments[first_idx-1].get("sceneId")==unsaved_batch[0]["sceneId"])):
            prev_sid = all_segments[first_idx - 1]["id"]
            prev_part = saved_by_seg.get(prev_sid) or prior_rows.get(prev_sid)
            if not prev_part and base_plan:
                prev_seg_obj = next((s for s in base_plan.get("segments", []) if s.get("id") == prev_sid), None)
                prev_shots = [s for s in sorted(base_plan.get("shots", []), key=lambda x: x.get("order", 0)) if s.get("segment") == prev_sid]
                if prev_seg_obj and prev_shots:
                    prev_part = dict(segment=prev_seg_obj, shots=prev_shots)

        repair_error = None
        repair_format_only = False
        per_seg_result = None
        batch_meta: dict = {}
        work = wb.store.run_dir(rid) / f"plan-batch-{batch_num:02d}" / "work"
        work.mkdir(parents=True, exist_ok=True)
        last_attempt = corrections.unit_limit(manifest, batch_label)
        first_attempt = corrections.unit_start(work, run, manifest, batch_label, basis)
        for attempt in range(first_attempt, last_attempt + 1):
            with connect(wb.db_path) as db:
                if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                    return []
            slot = wb._current_run_slot(run, task, manifest) or {}
            document = wb._document_mode(run, task, slot)
            scoped = _scoped_entries(
                prompts.document_entries(entries) if document else entries, script, all_segments, unsaved_batch, batch_num, len(batches),
                _compact_handoff(prev_part), silent_roles_list, base_plan,
                [], [], None, None,
            )
            trailer = prompts.draft_trailer("plan", scoped, mode="document" if document else "changes",
                                            writable_fields=writable or None)
            seg_budget_text = "；".join(f"{s['id']}（{s['duration_ms']}ms，场次 {s.get('sceneId') or '未标'}）" for s in unsaved_batch)
            budget_rule = "各段内窗口合计必须精确等于该段预算。"
            if legacy_max_ms is not None:
                budget_rule = f"所列毫秒数是旧版分镜实长。按返修要求安排本段，合计须在 {timeline.MIN_SEGMENT_MS} 至 {legacy_max_ms} 毫秒内。"
            if editable_segment:
                trailer += (f"\n只在 segments 提交 {batch_label} 的原 id 和专家点名的段字段："
                            + "、".join(editable_segment) + "。其余段字段由系统继承。")
            if editable_shots:
                trailer += (
                    "\n本段只写入以下镜号及字段：" + dumps(editable_shots)
                    + "。shots 只交点名镜头的补丁，每项写原 id 和要改的字段。"
                    "本段其他镜头和字段只供理解衔接，由系统继承。"
                )
                required = {k: required_fields[k] for k in editable_shots if k in required_fields}
                if required:
                    trailer += "\n本段以下各项均须落实：" + dumps(required)
            if not writable:
                trailer += (
                    f"\n本次分批起草 08 分镜（第 {batch_num}/{len(batches)} 批），仅编写以下拍摄段：{seg_budget_text}。"
                    "\nsegments 只包含本批这几段，shots 只包含本批这几段的镜头（按段内播放顺序排列）。"
                    "\n【系统统一编号规则】段号 segment 严格使用上述段号；你不需要编排全局镜号 id 或全局 order（可省略 id 与 order，由系统代码自动生成全局唯一镜号与顺序）。"
                    f"每个镜头窗口 duration_ms 只能为 1000、2000 或 3000 整数。{budget_rule}"
                    "若 dialogueCues 跨本段多个镜头，用 throughShotIndex（从 1 开始的本段第几个窗口整数）标明结束窗口；"
                    "若该段 strategy 为 grid，在对应 segment 写 gridPrompt 和 9 项 cells，每项用 shotIndex（从 1 开始的本段第几个窗口整数）与 visual。"
                    "\n每镜必须填写 visibleRoles（实际可见角色 ID 数组，空镜用 []）与 propStates（道具状态对象，无道具用 {}）。"
                    "\n不要重复输出其他批次的段或镜头。"
                )
            prompt = prompts.prompt_from(scoped, trailer, run["purpose"], document=document)
            repair = manifest.get("segmentRepair", {})
            cross_run_format_only = (
                repair.get("segment") == batch_label
                and bool(repair.get("formatOnly"))
                and formatrepair.can_repair_format_only(
                    repair.get("previousResponse"),
                    failure_origin="envelope",
                    kind="draft",
                    stage="plan",
                    batch_specs=unsaved_batch,
                    writable=WRITABLE["plan"],
                )
            )
            if repair.get("segment") == batch_label:
                if attempt == 1 and cross_run_format_only:
                    prompt = formatrepair.build_format_only_prompt(
                        trailer, repair.get("previousResponse"), [repair["error"]], patch_only=bool(writable)
                    )
                elif not cross_run_format_only:
                    prompt = wb._format_repair_prompt(prompt, repair.get("previousResponse"), [repair["error"]],
                                                      patch_only=bool(writable))

            request = ExecRequest(
                rid, run["purpose"], "draft", prompt, None if document else contracts.writing_schema(),
                run["session_mode"], work, run["requested_model"], run["requested_effort"],
                int(wb.get_setting("executor_timeout", 600)), [], manifest.get("executorConnection", {}),
            )
            if repair_error is not None:
                if repair_format_only:
                    request.prompt = formatrepair.build_format_only_prompt(trailer, previous, [repair_error], patch_only=bool(writable))
                else:
                    request.prompt = wb._format_repair_prompt(prompt, previous, [repair_error], patch_only=bool(writable))
            request.attempt = attempt
            from .savedreply import take_unit
            replaying = "_savedUnit" in manifest
            outcome = take_unit(manifest,basis,batch_label)
            if outcome is None:
                from .usageaccounting import record_dispatch_breakdown
                record_dispatch_breakdown(
                    work, f"{batch_label}-a{attempt}", scoped,
                    prompt=request.prompt, images=request.images,
                    is_format_repair=bool(repair_error is not None or repair.get("segment") == batch_label),
                )
                outcome = wb._send_run_request(run, task, manifest, request, slot=slot)
            if not outcome.ok and outcome.error_class != "schema":
                return wb._finish(
                    rid, "waiting_quota" if outcome.error_class == "quota" else "failed",
                    reason=outcome.error_class, diagnostic=f"{batch_label}：{outcome.diagnostic}", outcome=outcome,
                )
            failure_stage = "schema" if not outcome.ok else "envelope"
            try:
                if not outcome.ok:
                    raise ValueError(outcome.diagnostic)
                result = outcome.structured
                if replaying:
                    document = isinstance(result,dict) and "changes" not in result
                if document:
                    result = document_to_internal(run, task, result, None, WRITABLE["plan"])
                else:
                    result = bind_writing_reply(run, task, result)
                if result.get("kind") != "draft" or result.get("baseVersionId") != run["base_version_id"]:
                    raise ValueError("须提交对应基版的本批分镜")
                fields = {}
                changes = scoped_changes(result["changes"], set(writable)) if writable else result["changes"]
                for c in changes:
                    key = c["field"]
                    if key not in WRITABLE["plan"] or key in fields or c["targetId"] != task["artifact_id"]:
                        raise ValueError("稿件字段或目标不符")
                    fields[key] = normalize("plan", key, c["value"])
                failure_stage = "content"
                if writable:
                    checks = PlanCheck()
                    sid = batch_ids[0]
                    segment = next(s for s in base_plan["segments"] if s["id"] == sid)
                    from .structure import bind_unique
                    if isinstance(fields.get("segments"),list) and len(fields["segments"]) == 1:
                        bind_unique(fields["segments"], "id", [sid])
                    if isinstance(fields.get("shots"),list) and len(fields["shots"]) == 1:
                        bind_unique(fields["shots"], "id", editable_shots or {})
                    if editable_segment:
                        segment = patch_segment_fields(segment, fields.get("segments"), editable_segment, check=checks)
                    if sid in durations:
                        segment = dict(segment,duration_ms=durations[sid])
                    if sid in segment_durations:
                        segment = dict(segment, duration_ms=segment_durations[sid])
                    originals = [s for s in base_plan["shots"] if s["segment"] == sid]
                    shots = patch_shot_fields(originals, fields.get("shots"), editable_shots,
                                              required=required_fields, check=checks,
                                              silent_roles=silent_roles) if editable_shots else originals
                    if sid not in checks.pending_totals and any(
                            s["duration_ms"] != old["duration_ms"] for s, old in zip(shots, originals)):
                        total_ms = sum(s["duration_ms"] for s in shots)
                        if total_ms > timeline.MAX_SEGMENT_MS:
                            checks.add(f"{sid} 修改后总时长 {total_ms}ms 超过单段硬上限 {timeline.MAX_SEGMENT_MS}ms",
                                       segment=sid, field="duration_ms")
                        elif total_ms != unsaved_batch[0]["duration_ms"]:
                            checks.add(f"{sid} 修改镜头时长须符合本段时长预算，实际 {total_ms}ms，"
                                       f"应为 {unsaved_batch[0]['duration_ms']}ms", segment=sid, field="duration_ms")
                    checks.finish()
                    per_seg_result, batch_meta = {sid: dict(segment=segment, shots=shots)}, {}
                else:
                    per_seg_result, batch_meta = normalize_and_validate_batch(
                        fields, unsaved_batch, silent_roles, report_version_id=report_version_id, legacy_max_ms=legacy_max_ms,
                        legacy_base=base_plan if legacy_max_ms is not None else None,
                    )
                if not scope and batch_meta.get("decisionNotes"):
                    batch_plan = dict(batch_meta, segments=[part["segment"] for part in per_seg_result.values()],
                                      shots=[shot for part in per_seg_result.values() for shot in part["shots"]])
                    batch_meta["decisionNotes"] = decisions.valid_notes(decision_specs, "plan", batch_plan, batch_plan)
                break
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                previous = outcome.structured
                if previous is None:
                    raw = work.parent / f"raw-response-{attempt}.txt"
                    if raw.is_file():
                        previous = raw.read_text(encoding="utf-8")
                format_ok = formatrepair.can_repair_format_only(
                    previous,
                    failure_origin=failure_stage,
                    kind="draft",
                    stage="plan",
                    batch_specs=unsaved_batch,
                    writable=WRITABLE["plan"],
                )
                if not corrections.unit_failure(work, run, manifest, batch_label, basis, attempt, exc,
                                                decoded=failure_stage == "content",
                                                checks=getattr(exc, "checks", None), format_only=format_ok):
                    receipt = dict(segment=batch_label, error=str(exc), previousResponse=previous, formatOnly=format_ok)
                    (wb.store.run_dir(rid) / "segment-repair.json").write_bytes(canonical(receipt))
                    return wb._finish(
                        rid, "failed", reason="分段分镜校验失败",
                        diagnostic=f"{batch_label}：{exc}", outcome=outcome,
                    )
                repair_error = str(exc)
                repair_format_only = format_ok

        # Persist each validated segment immediately for checkpoint/resume.
        with transaction(wb.db_path) as db:
            if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                return []
            first_sid = unsaved_batch[0]["id"]
            for spec in unsaved_batch:
                sid = spec["id"]
                record = dict(per_seg_result[sid])
                if sid == first_sid and batch_meta:
                    record["meta"] = batch_meta
                saved_by_seg[sid] = record
                db.execute(
                    "INSERT INTO prompt_segment_result VALUES(?,?,?,?) "
                    "ON CONFLICT(task_id,basis,segment) DO UPDATE SET fields=excluded.fields",
                    (tid, basis, sid, dumps(record)),
                )
        corrections.unit_passed(work, run, manifest, batch_label, basis, attempt)

    if (shot_fields or segment_fields or segment_durations) and set(shot_scopes) | segment_fields.keys() | segment_durations.keys() == set(scope):
        assembled = {}
        if effective_shots:
            assembled["shots"] = [shot for part in saved_by_seg.values() for shot in part["shots"] if shot["id"] in effective_shots]
        seg_patch_ids = list(dict.fromkeys([*segment_fields.keys(), *segment_durations.keys()]))
        if seg_patch_ids:
            assembled["segments"] = [
                dict(
                    id=sid,
                    **{
                        f: saved_by_seg[sid]["segment"][f]
                        for f in dict.fromkeys([*(segment_fields.get(sid) or []), *(["duration_ms"] if sid in segment_durations else [])])
                    },
                )
                for sid in seg_patch_ids
            ]
    else:
        assembled = assemble_full_plan(all_segments, saved_by_seg, base_plan=base_plan if scope else None)
    changes = [
        dict(targetId=task["artifact_id"], field=k, value=v if isinstance(v, str) else dumps(v))
        for k, v in assembled.items()
    ]
    outcome.structured = dict(
        schemaVersion=1, kind="draft", runId=rid, inputFingerprint=run["input_hash"],
        baseVersionId=run["base_version_id"], changes=changes,
    )
    errors = wb._precheck(run, task, "draft", outcome.structured)
    if errors:
        return wb._finish(rid, "failed", reason="整稿校验失败", diagnostic="；".join(errors), outcome=outcome)
    (wb.store.run_dir(rid) / "result.json").write_bytes(canonical(outcome.structured))
    return wb._ingest(rid, "draft", outcome, 0)
