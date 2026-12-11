"""Per-location evidence for storyboard reminders, including saved pre-split drafts."""
import json
import re

from . import noteitems, noteprotocol, productionnotes as pn

FIELD = "productionNoteResponses"
RULING_INSTRUCTION = (
    "08 提醒仅改位置或说明时，expectedResponse 只写 id、whereIds、reason，工作台沿用本稿登记的 owner、status。"
    "新登记或确需改变分工时，已在分镜落实用 owner=plan、status=applied；明确转交 09 用 owner=prompts、"
    "status=reassign 并写转交理由。替换旧位置在同一条 edit 的 obsoleteWhereIds 列出本场已登记的旧编号。"
)


def locations(row):
    return row.get("whereIds") or ([row["where"]] if row.get("where") else [])


def prepare_scene_edit(edit, outer_obsolete, old, allowed):
    """Resolve unchanged fields and bind legacy retirement declarations to this scene's note."""
    response = edit["expectedResponse"]
    for field, keep_label in (("owner", "保持原负责人"), ("status", "保持原状态")):
        if old and (field not in response or response[field] in (
                keep_label, "保持原登记", "保持原登记不变")):
            response[field] = old.get(field)
    if response.get("owner") == "acting" and response.get("status") == "applied":
        response["owner"] = "plan"  # Legacy acting assignments belong to the storyboard stage.
    if (response.get("owner"), response.get("status")) not in (("plan", "applied"), ("prompts", "reassign")):
        current = f"原登记为 {old.get('owner')}/{old.get('status')}。" if old else "当前没有原登记。"
        return [current + RULING_INSTRUCTION]

    nested = edit.get("obsoleteWhereIds", [])
    if not isinstance(nested, list) or not isinstance(outer_obsolete, list):
        return ["作废位置须为编号数组或带本条提醒编号的声明数组"]
    obsolete = list(nested)
    for item in outer_obsolete:
        if isinstance(item, str):
            obsolete.append(item)
        elif isinstance(item, dict) and item.get("id") == edit.get("id") and isinstance(item.get("whereIds"), list):
            obsolete.extend(item["whereIds"])
        else:
            return ["作废声明须指向本条提醒及其旧位置"]
    if any(not isinstance(loc, str) or loc not in allowed or loc not in locations(old) for loc in obsolete):
        return ["仅可作废本条提醒在本场已登记的旧位置"]
    if any(loc in (response.get("whereIds") or []) for loc in obsolete):
        return ["作废位置不能同时作为新落点"]
    if obsolete:
        edit["obsoleteWhereIds"] = list(dict.fromkeys(obsolete))
    return []


def with_saved_parts(db, vid, rows):
    """Recover only checkpoint groups which reproduce this exact candidate's registration."""
    unresolved = {i: r for i,r in enumerate(rows) if isinstance(r, dict) and r.get("id")
                  and not r.get("reasonParts") and len(locations(r)) > 1}
    recovered = {}
    while vid and unresolved:
        version = db.execute("SELECT base_id,source_run_id FROM version WHERE id=?", (vid,)).fetchone()
        if not version:
            break
        vid, rid = version
        groups = {}
        for (value,) in db.execute(
            "SELECT s.fields FROM prompt_segment_progress p JOIN run r ON r.id=p.run_id "
            "JOIN prompt_segment_result s ON s.task_id=r.task_id AND s.basis=p.basis WHERE p.run_id=? "
            "ORDER BY json_extract(s.fields,'$.segment.order'),s.rowid", (rid,)
        ):
            for entry in json.loads(value).get("meta", {}).get(FIELD, []):
                for i, row in unresolved.items():
                    if all(row.get(k)==entry.get(k) for k in ("id","owner","status","reportVersionId")):
                        groups.setdefault(i, []).append(entry)
        for key, parts in groups.items():
            merged = pn.merge_segment_responses(parts)
            row = unresolved[key]
            if len(merged) != 1 or any(k in row and row[k] != merged[0].get(k) for k in
                                      ("owner", "status", "whereIds", "reason", "reportVersionId")):
                continue
            recovered[key] = dict(row, reasonParts=[dict(whereIds=locations(p), reason=p.get("reason", "")) for p in parts])
            unresolved.pop(key)
    return [recovered.get(i,r) for i,r in enumerate(rows)]


def project(rows, allowed):
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        locs = locations(row)
        kept = [loc for loc in locs if loc in allowed]
        evidence = [e for e in row.get("evidence", []) if e.get("whereId") in allowed]
        if not kept and not evidence:
            continue
        scoped = {k: v for k, v in row.items() if k not in ("where", "reasonParts", "reason")}
        scoped["whereIds"] = kept
        if "evidence" in row:
            scoped["evidence"] = evidence
        parts = row.get("reasonParts") or [dict(whereIds=locs, reason=row.get("reason", ""))]
        reasons = [p["reason"] for p in parts if not p.get("shared") and p.get("whereIds") and set(p["whereIds"]) <= allowed and p.get("reason")]
        if reasons:
            scoped["reason"] = "\n".join(dict.fromkeys(reasons))
        result.append(scoped)
    return result


def recheck_cited_reasons(anchor, rows, scene_id, locations_to_scenes):
    """Recognize explicit reminder citations whose quoted text belongs solely to another scene."""
    if not isinstance(anchor, str):
        return []
    notes = {r["id"]: r for r in rows if isinstance(r, dict) and r.get("reasonParts")}
    if not notes:
        return []
    markers = list(re.finditer(r"(?<![\w-])([\w-]+)\s+reason\s*[:：]\s*", anchor))
    if not markers or anchor[:markers[0].start()].strip():
        return []
    cited = []
    foreign = False
    for i, marker in enumerate(markers):
        key = marker[1]
        if key not in notes:
            return []
        end = markers[i + 1].start() if i + 1 < len(markers) else len(anchor)
        quote = anchor[marker.end():end].strip(' \t\n；;“”"')
        fragments = [p.strip() for p in re.split(r"…+|\.{3,}", quote) if p.strip()]
        if not fragments:
            return []
        matches = []
        for part in notes[key]["reasonParts"]:
            text = part.get("reason", "")
            offset = 0
            for fragment in fragments:
                found = text.find(fragment, offset)
                if found < 0:
                    break
                offset = found + len(fragment)
            else:
                matches.append(part)
        if not matches:
            return []
        if all(locations(p) and not p.get("shared")
               and all(loc in locations_to_scenes and locations_to_scenes[loc] != scene_id for loc in locations(p))
               for p in matches):
            foreign = True
        cited.append(key)
    return list(dict.fromkeys(cited)) if foreign else []


def apply_edits(base_rows, current, edits, basis):
    """Apply approved notes against the final shot text, preserving evidence outside each edit."""
    from .localrevision import prose
    rows = list(current.get(FIELD, []))
    prior = noteitems.distinct(base_rows)
    shots = {s["id"]: s for s in current["shots"]}
    segments = {s["id"]: [s, *(sh for sh in shots.values() if sh["segment"] == s["id"])] for s in current["segments"]}
    for edit in edits:
        response = edit["expectedResponse"]
        key = edit["id"]
        errors = noteprotocol.response_errors("plan", key, response, current, basis)
        if errors:
            raise noteprotocol.NoteConflict(key, errors)
        target = dict(response,reportVersionId=basis["reportVersionId"])
        if response["status"] == "reassign" and edit.get("sceneIds"):
            target["sceneIds"] = edit["sceneIds"]
        old = noteitems.target(prior,target,edit,"plan") or {}
        old_locs = locations(old)
        locs = locations(response)
        changed = set(locs) | set(edit.get("obsoleteWhereIds", []))
        kept = [loc for loc in old_locs if loc not in changed]
        if kept and old.get("status") != response["status"]:
            raise noteprotocol.NoteConflict(key, ["其他落点仍在使用原分工，请核对整条提醒的转交范围"])
        source_parts = old.get("reasonParts") or [dict(whereIds=old_locs, reason=old.get("reason", ""))]
        parts = []
        for part in source_parts:
            remaining = [loc for loc in part["whereIds"] if loc not in changed]
            if remaining:
                # An old undivided explanation stays in the aggregate, never attributed to a single scene.
                parts.append(dict(part, whereIds=remaining, **({"shared": True} if len(remaining)!=len(part["whereIds"]) else {})))
        parts.append(dict(whereIds=locs, reason=response["reason"]))
        ev = [e for e in old.get("evidence", []) if e.get("whereId") not in changed
              and shots.get(e.get("whereId"), {}).get("segment") not in changed]
        if response["status"] == "applied":
            for loc in locs:
                source = shots.get(loc) or segments.get(loc)
                quote = next((s.strip() for s in prose(source) if s.strip()), "")
                if not quote:
                    raise ValueError("缺少对应正文引文：" + loc)
                ev.append(dict(whereId=loc, quote=quote[:120]))
        row = dict(target, reasonParts=parts, evidence=ev,
                   whereIds=list(dict.fromkeys([*(loc for loc in old_locs if loc in kept or loc in locs), *locs])),
                   reason="\n".join(dict.fromkeys(p["reason"] for p in parts if p["reason"])))
        rows = noteitems.update(rows,row,edit,"plan")
        prior = noteitems.update(prior,row,edit,"plan")
    return dict(current, **{FIELD: rows})
