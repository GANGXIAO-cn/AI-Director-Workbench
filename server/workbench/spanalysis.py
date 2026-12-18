"""Read publisher suggestions and resolve local creative sources. No operational scoring."""
import json
from pathlib import Path
import re

from . import spfeedback


def local_sources(db, pid, ids, root):
    found = {}
    for start in range(0, len(ids), 400):
        part = ids[start : start + 400]
        marks = ",".join("?" for _ in part)
        rows = db.execute(
            f"""SELECT w.uid,w.source,t.code,s.summary
        FROM sp_work w LEFT JOIN kickoff k ON w.source='episode:'||k.episode_id
        LEFT JOIN topic t ON t.id=coalesce(w.topic_id,k.topic_id) AND t.project_id=w.project_id
        LEFT JOIN topic_summary s ON s.project_id=t.project_id AND s.topic_code=t.code
        WHERE w.project_id=? AND w.uid IN ({marks})""",
            (pid, *part),
        )
        for r in rows:
            uid, source = r["uid"], r["source"] or ""
            if r["code"]:
                found[uid] = {"code": r["code"]}
                if r["summary"]:
                    found[uid]["summary"] = r["summary"]
            elif root and source.startswith("remake:"):
                sid = source.removeprefix("remake:")
                if not re.fullmatch(r"[a-zA-Z0-9_-]{4,64}", sid):
                    continue
                folder = Path(root) / "remake_sessions"
                try:
                    path = folder / sid / "state.json"
                    if not path.resolve().is_relative_to(folder.resolve()):
                        continue
                    item = json.loads(path.read_bytes())
                except (OSError, ValueError):
                    continue
                if (
                    isinstance(item, dict)
                    and item.get("projectId") == pid
                    and item.get("id") == sid
                    and item.get("publishingWork") in (None, uid)
                    and isinstance(item.get("title"), str)
                ):
                    found[uid] = {"title": item["title"][:200]}
    return found


def evidence(db, pid, *, root=None):
    """Freeze one project. Scope describes each publisher result, never an input filter."""
    result = dict(
        schema_version=spfeedback.FORMAT, platform="project", version=None, directions=[], works=[]
    )
    rec = spfeedback.cached(db, pid)
    if not spfeedback.usable(rec):
        return result
    body = json.loads(rec["body"])
    directions = body["directions"]
    relevant = {w["work_uid"] for w in body["works"] if w["outcomes"]}
    local = local_sources(db, pid, sorted(relevant), root)
    works = []
    for item in body["works"]:
        uid = item["work_uid"]
        outcomes = item["outcomes"]
        if uid in relevant:
            works.append(dict(work_uid=uid, outcomes=outcomes, **local.get(uid, {})))
    result.update(
        version=body["version"],
        generated_at=body["generated_at"],
        rule_version=body["rule_version"],
        syncedAt=rec["synced_at"],
        freshness=json.loads(rec["freshness"]),
        directions=directions,
        works=works,
    )
    return result


def creative_only(value):
    """Old text is not a score. Keep only structured comparisons from prior research."""
    if not value or value.get("schema_version") == spfeedback.FORMAT:
        return value
    keys = ("scope","window","series","purpose","form","band_start_sec","labels","weight","state")
    directions = [{k:d[k] for k in keys} for d in value.get("directions", []) if all(k in d for k in keys)]
    return dict(platform=value.get("platform", "project"), version=value.get("version"),
                schema_version="legacy", directions=directions, works=[])


def safe_cards(cards, feedback):
    if feedback and feedback.get("schema_version") == spfeedback.FORMAT:
        return cards
    result = []
    for card in cards:
        clean = {k:v for k,v in card.items() if k != "feedbackUse"}
        use = card.get("feedbackUse")
        if isinstance(use,dict):
            # Old positions are meaningful only in the exact, unfiltered original.
            works = (feedback or {}).get("works", [])
            refs = []
            for ref in use.get("sources", []):
                index = ref.get("index")
                if type(index) is not int or index < 0:
                    continue
                group = ref.get("group")
                if group == "works" and index < len(works):
                    uid = works[index].get("work_uid")
                    if isinstance(uid,str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",uid):
                        refs.append(dict(work=uid))
                elif group == "references":
                    refs.append(dict(external=index+1))
            clean["legacyCitations"] = refs
        result.append(clean)
    return result


def copy_rows(table, rows, legacy):
    """Filter before inserting into the replica, including SQLite spare space."""
    for source in rows:
        record = dict(source)
        if table == "sp_feedback_v2" and record["body"]:
            if json.loads(record["body"]).get("schema_version") != spfeedback.FORMAT:
                record.update(version=None, body=None, freshness=None, synced_at=None)
        elif table == "sp_research":
            record["evidence"] = json.dumps(creative_only(json.loads(record["evidence"])), ensure_ascii=False)
        elif table in ("free_turn", "sp_research_progress"):
            key, field = ("id","reply") if table == "free_turn" else ("turn","cards")
            if record[key] in legacy and record[field]:
                record[field] = json.dumps(safe_cards(json.loads(record[field]),legacy[record[key]]), ensure_ascii=False)
        yield tuple(record.values())
