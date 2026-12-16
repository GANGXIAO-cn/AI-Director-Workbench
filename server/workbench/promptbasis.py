"""Per-segment source tracking, not an approval or a content-quality receipt."""
import json
from . import timeline
from .storage import canonical, sha256_bytes

V2_PREFIX = "v2:"


def legacy_hashes(plan):
    """Historical v1 formula (sensitive to global shot['order'])."""
    return {
        s["id"]: sha256_bytes(canonical(dict(segment=s, shots=[w for w in plan.get("shots", []) if w["segment"] == s["id"]])))
        for s in (plan or {}).get("segments", [])
    }


def hashes(plan):
    """Order-independent v2 per-segment hashes marked with V2_PREFIX."""
    return {
        sid: V2_PREFIX + sha256_bytes(canonical(unit))
        for sid, unit in timeline.ordered_segment_units(plan).items()
    }


def algorithm(digest):
    if not isinstance(digest, str) or not digest:
        return "missing"
    return "v2" if digest.startswith(V2_PREFIX) else "v1"


def basis(db, vid):
    row = db.execute("SELECT segments FROM version_plan_basis WHERE version_id=?", (vid,)).fetchone()
    return json.loads(row[0]) if row else {}


def _episode_plan_versions(db, eid):
    if db is None or not eid:
        return []
    rows = db.execute(
        "SELECT v.id, v.content FROM version v JOIN artifact a ON a.id=v.artifact_id "
        "WHERE a.episode_id=? AND a.stage='plan' ORDER BY v.display_no DESC, v.rowid DESC",
        (eid,),
    ).fetchall()
    out = []
    for r in rows:
        try:
            doc = json.loads(r[1])
        except (ValueError, TypeError):
            continue
        if isinstance(doc, dict):
            out.append((r[0], doc, legacy_hashes(doc), hashes(doc)))
    return out


def match_segments(db, eid, vid, plan, entries=None, *, known=None):
    """Verify prompt segment basis against current plan with full v1/v2/missing compatibility."""
    if entries is None and db is not None and vid:
        row = db.execute("SELECT content FROM version WHERE id=?", (vid,)).fetchone()
        entries = json.loads(row[0]).get("segments", {}) if row else {}
    entries = entries or {}
    known = basis(db, vid) if known is None and db is not None and vid else (known or {})
    current_v2 = hashes(plan)
    current_v1 = legacy_hashes(plan)
    history = None
    per_seg = {}
    for sid, cur_v2 in current_v2.items():
        stored = known.get(sid)
        alg = algorithm(stored)
        if sid not in entries:
            per_seg[sid] = dict(status="missing_prompt", matched=False, algorithm=alg, stored=stored, current=cur_v2)
            continue
        if alg == "missing":
            per_seg[sid] = dict(status="unknown", matched=False, algorithm="missing", stored=None, current=cur_v2)
            continue
        if alg == "v2":
            ok = stored == cur_v2
            per_seg[sid] = dict(
                status="matched" if ok else "changed", matched=ok, algorithm="v2",
                verifiedVia="v2_direct", stored=stored, current=cur_v2,
            )
            continue
        # Legacy unmarked v1 digest: first check direct v1 equality, then verify against historical plans using v2.
        if stored == current_v1.get(sid):
            per_seg[sid] = dict(
                status="matched", matched=True, algorithm="v1",
                verifiedVia="v1_direct", stored=stored, current=cur_v2,
            )
            continue
        if history is None:
            history = _episode_plan_versions(db, eid)
        hist_hit = next((h for h in history if h[2].get(sid) == stored), None)
        if hist_hit is not None:
            hist_vid, _hist_doc, _hist_v1, hist_v2 = hist_hit
            ok = hist_v2.get(sid) == cur_v2
            per_seg[sid] = dict(
                status="matched" if ok else "changed", matched=ok, algorithm="v1",
                verifiedVia="v1_history_v2", sourcePlanVersionId=hist_vid, stored=stored, current=cur_v2,
            )
        else:
            per_seg[sid] = dict(
                status="changed", matched=False, algorithm="v1",
                verifiedVia="v1_unmatched", stored=stored, current=cur_v2,
            )
    return dict(
        segments=per_seg,
        matched=sorted(s for s, r in per_seg.items() if r["matched"]),
        changed=sorted(s for s, r in per_seg.items() if r["status"] == "changed"),
        unknown=sorted(s for s, r in per_seg.items() if r["status"] == "unknown"),
        missingPrompt=sorted(s for s, r in per_seg.items() if r["status"] == "missing_prompt"),
    )


def record(db, vid, base_id, content, plan, scope=None, restored_from=None):
    entries = content.get("segments", {})
    if restored_from:
        values = basis(db, restored_from)
    else:
        old = db.execute("SELECT content FROM version WHERE id=?", (base_id,)).fetchone() if base_id else None
        previous = json.loads(old[0]).get("segments", {}) if old else {}
        values = basis(db, base_id) if base_id else {}
        changed = set(scope) if scope is not None else {sid for sid, entry in entries.items() if entry != previous.get(sid)}
        current = hashes(plan)
        values.update({sid: current[sid] for sid in changed if sid in current})
    values = {sid: h for sid, h in values.items() if sid in entries}
    db.execute(
        "INSERT INTO version_plan_basis VALUES(?,?) ON CONFLICT(version_id) DO UPDATE SET segments=excluded.segments",
        (vid, json.dumps(values)),
    )


def resolve(wb, db, eid, vid):
    version = db.execute("SELECT content,created_at FROM version WHERE id=?", (vid,)).fetchone()
    entries = json.loads(version["content"]).get("segments", {})
    from .videogroups import read
    plan = read(db,eid,wb._adopted_content(db, eid, "plan") or {})
    current = hashes(plan)
    # Existing content/reference checks already run at adoption. This only
    # settles the source changes actually represented by this adopted version.
    matched = set(match_segments(db, eid, vid, plan, entries=entries)["matched"])
    order = [s["id"] for s in sorted(plan.get("segments", []), key=lambda s: s["order"])]
    joints = {"joint:" + a + "-" + b: {a, b} for a, b in zip(order, order[1:])}
    lookup={p["segment"]:g for g,parts in plan.get("generationMap",{}).items() for p in parts}
    joints.update({"joint:"+a+"-"+b:{lookup[a],lookup[b]} for a,b in zip(lookup,list(lookup)[1:])})
    for item in db.execute("SELECT * FROM impact WHERE episode_id=? AND state='pending' AND kind='plan_change'", (eid,)).fetchall():
        if item["created_at"] > version["created_at"]:
            continue
        target = item["target_ref"]
        scope = {lookup.get(target[8:],target[8:])} if target.startswith("prompts:") else joints.get(target, set())
        if not scope:
            continue
        valid = set(matched)
        # Historical prompt versions have no source map. An unchanged neighbour
        # is not made stale merely because the other side was edited.
        if item["source_ref"].startswith("plan:"):
            before = db.execute(
                "SELECT b.content FROM version v JOIN version b ON b.id=v.base_id WHERE v.id=?",
                (item["source_ref"][5:],),
            ).fetchone()
            old = hashes(json.loads(before[0])) if before else {}
            valid.update(sid for sid in scope if sid in entries and sid in current and old.get(sid) == current[sid])
        if scope <= valid:
            db.execute("UPDATE impact SET state='resolved' WHERE id=?", (item["id"],))
