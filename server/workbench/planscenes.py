"""Scene-level boundary, scoping, and progress accounting for 08 storyboard review.

Every 08 content review, reminder/reference check, expert ruling, and revision
acceptance operates strictly on one adopted scene (分场) at a time. Cross-scene
manuscript text, boundary shots, image usage records, and review opinions are
never attached to another scene's request.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .errors import Rejected


SCENE_CACHE_PREFIX = "scene:"


def scene_cache_key(scene_id: str) -> str:
    return f"{SCENE_CACHE_PREFIX}{scene_id}"


def _adopted_scene_order(script: dict | None, scenes_doc: dict | None = None) -> list[str]:
    order: list[str] = []
    for doc in (scenes_doc, script):
        if not isinstance(doc, dict):
            continue
        for item in doc.get("scenes") or []:
            if isinstance(item, dict):
                sid = item.get("id")
                if isinstance(sid, str) and sid.strip() and sid.strip() not in order:
                    order.append(sid.strip())
    return order


def resolve_plan_scenes(
    plan: dict,
    script: dict | None = None,
    scenes_doc: dict | None = None,
) -> dict[str, Any]:
    """Map every storyboard segment and shot strictly to its adopted scene ID.

    Never guesses a scene by adjacent timing or shot-ID prefix, and never merges
    ambiguous segments from different scenes into one review unit.
    """
    script_seg_scene: dict[str, str] = {}
    if isinstance(script, dict):
        for seg in script.get("shootingSegments") or []:
            if isinstance(seg, dict) and isinstance(seg.get("id"), str) and isinstance(seg.get("sceneId"), str):
                sid = seg["id"].strip()
                sc = seg["sceneId"].strip()
                if sid and sc:
                    script_seg_scene[sid] = sc

    shots_by_seg: dict[str, list[dict]] = {}
    for shot in sorted(plan.get("shots") or [], key=lambda s: s.get("order", 0)):
        if isinstance(shot, dict) and isinstance(shot.get("segment"), str):
            shots_by_seg.setdefault(shot["segment"], []).append(shot)

    ordered_segments = sorted(
        [s for s in (plan.get("segments") or []) if isinstance(s, dict) and isinstance(s.get("id"), str)],
        key=lambda s: s.get("order", 0),
    )

    seg_to_scene: dict[str, str] = {}
    shot_to_scene: dict[str, str] = {}
    authoritative_segs: set[str] = set()
    unresolved: list[str] = []

    for seg in ordered_segments:
        seg_id = seg["id"]
        seg_shots = shots_by_seg.get(seg_id, [])
        shot_scenes = list(
            dict.fromkeys(
                sc.strip()
                for sh in seg_shots
                for sc in [(sh.get("origin") or {}).get("scene") if isinstance(sh.get("origin"), dict) else None]
                if isinstance(sc, str) and sc.strip()
            )
        )
        explicit_scene = script_seg_scene.get(seg_id)
        stored_scene = seg.get("sceneId").strip() if isinstance(seg.get("sceneId"), str) and seg.get("sceneId").strip() else None

        if explicit_scene:
            # Adopted 05 script shootingSegments is authoritative.
            resolved = explicit_scene
            authoritative_segs.add(seg_id)
        elif stored_scene:
            # Legacy drafts preserve their stored segment sceneId over free-text shot origins.
            resolved = stored_scene
        elif len(shot_scenes) > 1:
            raise Rejected(
                f"拍摄段 {seg_id} 存在多个来源场号（{'、'.join(shot_scenes)}），不能跨场拼审，请核对来源场号"
            )
        elif shot_scenes:
            resolved = shot_scenes[0]
        else:
            resolved = None

        if resolved:
            seg_to_scene[seg_id] = resolved
            for sh in seg_shots:
                if isinstance(sh.get("id"), str):
                    shot_to_scene[sh["id"]] = resolved
        else:
            unresolved.append(seg_id)

    adopted_order = _adopted_scene_order(script, scenes_doc)

    if unresolved:
        if seg_to_scene or len(adopted_order) > 1:
            raise Rejected(
                f"拍摄段 {'、'.join(unresolved)} 缺少来源场号，不能按相邻段猜测归属或将多场合并，请先核对来源场号"
            )
        # Legacy/minimal single-scene draft with at most one known scene and no annotations anywhere:
        default_scene = (adopted_order or ["SCENE_01"])[0]
        for seg_id in unresolved:
            seg_to_scene[seg_id] = default_scene
            for sh in shots_by_seg.get(seg_id, []):
                if isinstance(sh.get("id"), str):
                    shot_to_scene[sh["id"]] = default_scene

    present_scenes: list[str] = []
    for sc in adopted_order:
        if sc in seg_to_scene.values() and sc not in present_scenes:
            present_scenes.append(sc)
    for seg in ordered_segments:
        sc = seg_to_scene[seg["id"]]
        if sc not in present_scenes:
            present_scenes.append(sc)

    grouped: list[dict[str, Any]] = []
    by_scene: dict[str, dict[str, Any]] = {}
    normalized_shot_scenes: dict[str, dict[str, str]] = {}
    for idx, sc in enumerate(present_scenes, 1):
        segs = [dict(s, sceneId=sc) for s in ordered_segments if seg_to_scene[s["id"]] == sc]
        seg_ids = [s["id"] for s in segs]
        shots = []
        for sid in seg_ids:
            for sh in shots_by_seg.get(sid, []):
                if sid in authoritative_segs:
                    origin = sh.get("origin") if isinstance(sh.get("origin"), dict) else {}
                    old_scene = origin.get("scene") if isinstance(origin.get("scene"), str) else ""
                    if old_scene != sc:
                        if isinstance(sh.get("id"), str):
                            normalized_shot_scenes[sh["id"]] = {"from": old_scene, "to": sc}
                        sh = dict(sh, origin=dict(origin, scene=sc))
                shots.append(sh)
        shot_ids = [sh["id"] for sh in shots if isinstance(sh.get("id"), str)]
        unit = dict(
            sceneId=sc,
            order=idx,
            segments=segs,
            segmentIds=seg_ids,
            shots=shots,
            shotIds=shot_ids,
        )
        grouped.append(unit)
        by_scene[sc] = unit

    return dict(
        sceneOrder=present_scenes,
        scenes=grouped,
        byScene=by_scene,
        segToScene=seg_to_scene,
        shotToScene=shot_to_scene,
        normalizedShotScenes=normalized_shot_scenes,
    )


def locate_targets_to_scenes(
    plan: dict,
    script: dict | None,
    target_ids: list[str] | set[str],
    scenes_doc: dict | None = None,
) -> list[str]:
    """Resolve any combination of scene IDs, segment IDs, and shot IDs to ordered scene IDs."""
    info = resolve_plan_scenes(plan, script, scenes_doc)
    found: set[str] = set()
    for tid in target_ids or []:
        if not isinstance(tid, str):
            continue
        if tid in info["byScene"]:
            found.add(tid)
        elif tid in info["segToScene"]:
            found.add(info["segToScene"][tid])
        elif tid in info["shotToScene"]:
            found.add(info["shotToScene"][tid])
    return [sc for sc in info["sceneOrder"] if sc in found]


def filter_same_scene_handoffs(handoffs: list[dict], seg_to_scene: dict[str, str], scene_id: str) -> list[dict]:
    """Keep only intra-scene segment handoffs; strip all cross-scene boundary shots."""
    result = []
    for edge in handoffs or []:
        shot = edge.get("shot") if isinstance(edge, dict) else None
        if not isinstance(shot, dict):
            continue
        edge_seg = shot.get("segment")
        if seg_to_scene.get(edge_seg) != scene_id:
            continue
        related = [sid for sid in (edge.get("related") or []) if seg_to_scene.get(sid) == scene_id]
        if not related:
            continue
        counterparts = {}
        for side, mapping in (edge.get("counterparts") or {}).items():
            if isinstance(mapping, dict):
                kept = {k: v for k, v in mapping.items() if seg_to_scene.get(k) == scene_id}
                if kept:
                    counterparts[side] = kept
        result.append(dict(edge, related=related, counterparts=counterparts))
    return result


def dedupe_scene_references(rows: list[dict], scene_shot_ids: set[str]) -> list[dict]:
    """Attach each reference image at most once per scene, preserving all matching shot IDs."""
    by_vid: dict[str, dict] = {}
    order: list[str] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        vid = row.get("assetVersionId")
        if not isinstance(vid, str) or not vid:
            continue
        ref = row.get("reference") if isinstance(row.get("reference"), dict) else {}
        shots = [s for s in (ref.get("shots") or row.get("shots") or []) if s in scene_shot_ids]
        if not shots:
            continue
        if vid not in by_vid:
            binding = dict(row.get("binding") or {}, shots=list(dict.fromkeys(shots)))
            entry = dict(row)
            if "reference" in entry:
                entry["reference"] = dict(ref, shots=list(dict.fromkeys(shots)))
            if "binding" in entry or binding:
                entry["binding"] = binding
            if "shots" in entry and "reference" not in entry:
                entry["shots"] = list(dict.fromkeys(shots))
            by_vid[vid] = entry
            order.append(vid)
        else:
            existing = by_vid[vid]
            if "reference" in existing and isinstance(existing["reference"], dict):
                merged = list(dict.fromkeys([*(existing["reference"].get("shots") or []), *shots]))
                existing["reference"]["shots"] = merged
                if isinstance(existing.get("binding"), dict):
                    existing["binding"]["shots"] = merged
            elif "shots" in existing:
                existing["shots"] = list(dict.fromkeys([*(existing.get("shots") or []), *shots]))
    return [by_vid[vid] for vid in order]


def _mentions_scene(text: str, scene_id: str) -> bool:
    if not text or not scene_id:
        return False
    pattern = r"(?<![A-Za-z0-9_-])" + re.escape(scene_id) + r"(?![A-Za-z0-9_-])"
    return bool(re.search(pattern, text))


def filter_scene_notes(notes, scene_id: str, all_scene_ids: set[str] | list[str]):
    """Keep only notes scoped to scene_id; never leak episode-wide free text mentioning other scenes."""
    other_scenes = {s for s in all_scene_ids if s and s != scene_id}
    if not notes:
        return notes
    if isinstance(notes, list):
        if not other_scenes:
            return notes
        kept = []
        for item in notes:
            if not isinstance(item, dict):
                continue
            sids = item.get("sceneIds")
            if isinstance(sids, list) and sids:
                if scene_id in sids:
                    kept.append(item)
                continue
            text = str(item.get("note") or "")
            if any(_mentions_scene(text, other) for other in other_scenes) and not _mentions_scene(text, scene_id):
                continue
            kept.append(item)
        return kept
    if isinstance(notes, str):
        if not other_scenes:
            return notes
        kept_lines = [
            line for line in notes.splitlines()
            if line.strip()
            and _mentions_scene(line, scene_id)
            and not any(_mentions_scene(line, other) for other in other_scenes)
        ]
        return "\n".join(kept_lines)
    return None


def assert_single_scene_scope(scene_id: str, packet: dict, all_scene_ids: set[str] | list[str]) -> None:
    """Guardrail checked immediately before dispatching any 08 content review request."""
    if not isinstance(scene_id, str) or not scene_id.strip():
        raise Rejected("08 分镜审核请求缺少明确场号")
    other_scenes = {s for s in all_scene_ids if s and s != scene_id}
    if not other_scenes:
        return
    for key in ("previousHandoff", "nextPreview", "neighborScenes"):
        if packet.get(key):
            raise Rejected(f"08 分镜审核严禁携带跨场字段：{key}")
    for sc in packet.get("scriptScenes") or []:
        if isinstance(sc, dict) and sc.get("id") in other_scenes:
            raise Rejected(f"08 分镜审核请求混入他场剧本：{sc.get('id')}")
    for seg in packet.get("segments") or []:
        if isinstance(seg, dict) and seg.get("sceneId") in other_scenes:
            raise Rejected(f"08 分镜审核请求混入他场拍摄段：{seg.get('id')}")
    for sh in packet.get("shots") or []:
        origin_scene = (sh.get("origin") or {}).get("scene") if isinstance(sh, dict) and isinstance(sh.get("origin"), dict) else None
        if origin_scene in other_scenes:
            raise Rejected(f"08 分镜审核请求混入他场镜头：{sh.get('id')}")
    notes = packet.get("notes")
    if isinstance(notes, str) and notes.strip():
        for other in sorted(other_scenes):
            if _mentions_scene(notes, other):
                raise Rejected(f"08 分镜审核请求备注混入他场内容：{other}")
    elif isinstance(notes, list):
        for item in notes:
            if isinstance(item, dict):
                sids = item.get("sceneIds")
                if isinstance(sids, list) and sids and scene_id not in sids and any(s in other_scenes for s in sids):
                    raise Rejected(f"08 分镜审核请求提醒混入他场条目：{item.get('id', '')}")


def scene_review_summary(db, episode_id: str, version_id: str, store=None) -> dict[str, Any] | None:
    """Build per-scene 08 review progress, actual request counts, cache reuse, and receipt-backed token accounting."""
    from . import usageaccounting

    ver = db.execute("SELECT * FROM version WHERE id=?", (version_id,)).fetchone()
    if not ver:
        return None
    art = db.execute("SELECT * FROM artifact WHERE id=?", (ver["artifact_id"],)).fetchone()
    if not art or art["stage"] != "plan":
        return None
    try:
        plan = json.loads(ver["content"])
    except (ValueError, TypeError):
        return None
    script_art = db.execute(
        "SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='script'", (episode_id,)
    ).fetchone()
    script = None
    if script_art and script_art["adopted_version_id"]:
        srow = db.execute("SELECT content FROM version WHERE id=?", (script_art["adopted_version_id"],)).fetchone()
        if srow:
            try:
                script = json.loads(srow["content"])
            except (ValueError, TypeError):
                script = None
    try:
        resolved = resolve_plan_scenes(plan, script)
    except Rejected:
        return None

    # Gather latest review and its issues for this version
    rev = db.execute(
        "SELECT * FROM review WHERE version_id=? AND pass='plan' AND coalesce(scope,'')='' ORDER BY pass_no DESC LIMIT 1",
        (version_id,),
    ).fetchone()
    issues_by_scene: dict[str, list[dict]] = {sc: [] for sc in resolved["sceneOrder"]}
    if rev:
        for row in db.execute(
            "SELECT i.*, w.reason AS waiver_reason FROM issue i LEFT JOIN waiver w ON w.issue_id=i.id WHERE i.review_id=?",
            (rev["id"],),
        ).fetchall():
            loc = json.loads(row["loc"]) if isinstance(row["loc"], str) else {}
            obj_id = loc.get("objectId") or ""
            sc = (
                obj_id
                if obj_id in resolved["byScene"]
                else resolved["segToScene"].get(obj_id) or resolved["shotToScene"].get(obj_id)
            )
            if sc and sc in issues_by_scene:
                issues_by_scene[sc].append(
                    dict(
                        id=row["id"],
                        anchor=loc.get("anchor") or obj_id,
                        objectId=obj_id,
                        reason=row["reason"],
                        category=row["category"],
                        blocking=bool(row["blocking"]),
                        waived=bool(row["waiver_reason"]),
                    )
                )

    # Check cached scene results from in-progress or completed review runs on this version
    run_rows = db.execute(
        """SELECT r.id, r.task_id, r.purpose, r.status, r.format_attempts, r.input_hash, r.manifest_relpath
           FROM run r JOIN task t ON t.id=r.task_id
           WHERE t.artifact_id=? AND (r.target_version_id=? OR r.base_version_id=?) ORDER BY r.rowid""",
        (art["id"], version_id, version_id),
    ).fetchall()

    cached_scenes: dict[str, dict] = {}
    active_scene: str | None = None
    for rr in run_rows:
        if rr["purpose"] != "review":
            continue
        prog = db.execute(
            "SELECT current_segment, basis FROM prompt_segment_progress WHERE run_id=?", (rr["id"],)
        ).fetchone()
        if prog:
            cur = prog["current_segment"] or ""
            if cur.startswith(SCENE_CACHE_PREFIX):
                cur = cur[len(SCENE_CACHE_PREFIX):]
            if rr["status"] == "running" and cur in resolved["byScene"]:
                active_scene = cur
            for crow in db.execute(
                "SELECT segment,fields FROM prompt_segment_result WHERE task_id=? AND basis=?",
                (rr["task_id"], prog["basis"]),
            ).fetchall():
                key = crow["segment"] or ""
                if key.startswith(SCENE_CACHE_PREFIX):
                    scene = key[len(SCENE_CACHE_PREFIX):]
                    try:
                        record=json.loads(crow["fields"])
                    except (ValueError,TypeError):
                        continue
                    if (isinstance(record,dict) and record.get("sceneId")==scene and scene in resolved["byScene"]
                            and record.get("segments")==list(resolved["byScene"][scene]["segmentIds"])):
                        cached_scenes[scene]=record

    # Count actual model requests, retries, cache reuses, and token receipts from durable logs/receipts.
    accounting = dict(
        firstReviewCalls=0,
        expertCalls=0,
        acceptanceCalls=0,
        retryCalls=0,
        reusedScenes=0,
        tokens=dict(input=0, output=0, total=0, knownRequests=0, unknownRequests=0),
    )
    all_receipts: list[dict] = []
    reused_scene_ids: set[str] = set()

    for rr in run_rows:
        rid = rr["id"]
        if store is not None:
            run_dir = store.run_dir(rid)
            all_receipts.extend(usageaccounting.load_directory_receipts(run_dir))
            events_path = run_dir / "scene-review-events.jsonl"
            if events_path.is_file():
                for line in events_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    ekind = ev.get("kind")
                    if ekind == "first_review":
                        accounting["firstReviewCalls"] += 1
                    elif ekind == "retry":
                        accounting["retryCalls"] += 1
                    elif ekind == "cache_reuse":
                        sc = ev.get("sceneId")
                        if isinstance(sc, str) and sc:
                            reused_scene_ids.add(sc)
                continue
        # Fallback only when no scene-review event log exists on disk
        retries = max(0, int(rr["format_attempts"] or 0))
        if rr["purpose"] == "review" and rr["status"] in ("succeeded", "failed", "running"):
            accounting["firstReviewCalls"] += 1
            accounting["retryCalls"] += retries
        elif rr["purpose"] in ("revise", "create"):
            accounting["retryCalls"] += retries

    # Count expert ruling vs acceptance decisions recorded for this version
    for drow in db.execute(
        "SELECT detail FROM ai_decision WHERE ref=? AND kind='expert_judgment' AND reverted_at IS NULL",
        (version_id,),
    ).fetchall():
        try:
            detail = json.loads(drow["detail"]) if isinstance(drow["detail"], str) else {}
        except ValueError:
            detail = {}
        if detail.get("acceptance"):
            accounting["acceptanceCalls"] += 1
            for inh_seg in (detail["acceptance"].get("inherited") or []):
                inh_sc = resolved["segToScene"].get(inh_seg)
                if inh_sc:
                    reused_scene_ids.add(inh_sc)
        else:
            accounting["expertCalls"] += 1

    accounting["reusedScenes"] = len(reused_scene_ids)
    if all_receipts:
        summarized = usageaccounting.summarize_receipts(all_receipts)["knownTotals"]
        accounting["tokens"] = dict(
            input=summarized["inputTokens"],
            output=summarized["outputTokens"],
            total=summarized["totalTokens"],
            knownRequests=summarized["knownRequests"],
            unknownRequests=summarized["unknownRequests"],
        )

    scenes_out = []
    counts = dict(total=len(resolved["scenes"]), passed=0, needsRevision=0, pending=0)
    for unit in resolved["scenes"]:
        sc = unit["sceneId"]
        sc_issues = issues_by_scene.get(sc, [])
        unresolved_issues = [i for i in sc_issues if i["blocking"] and not i["waived"]]
        if rev:
            status = "needs_revision" if unresolved_issues else "passed"
        elif sc in cached_scenes:
            saved=cached_scenes[sc]
            for index, finding in enumerate(saved.get("issues") or []):
                if not isinstance(finding,dict):
                    continue
                loc=finding.get("location") or {}
                sc_issues.append(dict(id=scene_cache_key(sc)+":"+str(index),
                    anchor=loc.get("anchor") or loc.get("objectId"), objectId=loc.get("objectId"),
                    reason=finding.get("reason"),category=finding.get("category"),
                    blocking=finding.get("decision")=="return",waived=False))
            if saved.get("decision")=="return" or any(i["blocking"] for i in sc_issues):
                status="needs_revision"
            elif saved.get("decision")=="pass" and not sc_issues:
                status="passed"
            else:
                status="pending"
        elif sc == active_scene:
            status = "reviewing"
        else:
            status = "pending"
        if status == "passed":
            counts["passed"] += 1
        elif status == "needs_revision":
            counts["needsRevision"] += 1
        else:
            counts["pending"] += 1
        scenes_out.append(
            dict(
                sceneId=sc,
                status=status,
                segments=unit["segmentIds"],
                shots=unit["shotIds"],
                issues=sc_issues,
            )
        )

    return dict(
        unit="scene",
        counts=counts,
        accounting=accounting,
        scenes=scenes_out,
    )
