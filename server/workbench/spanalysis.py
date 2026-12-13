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
        schema_version="2.0", platform="project", version=None, directions=[], works=[], references=[]
    )
    rec = spfeedback.cached(db, pid)
    if not spfeedback.usable(rec):
        return result
    body = json.loads(rec["body"])
    directions = body["directions"]
    examples = {uid for d in directions for uid in d["example_work_uids"]}
    examples.update(d["counter_work_uid"] for d in directions if d["counter_work_uid"])
    # A publisher can report individual outcomes before it has enough data for a direction.
    relevant = examples | {w["work_uid"] for w in body["works"] if w["outcomes"]}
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
        references=body["references"],
    )
    return result


def creative_only(value):
    """Preserve pre-V2 history on disk. Never replay its account or observation details."""
    if not value or value.get("schema_version") == "2.0":
        return value
    fields = ("platform", "range", "status", "samples", "examples", "counter", "weight", "shared")
    return dict(
        platform=value.get("platform", "all"),
        version=value.get("version"),
        groups=[{k: g[k] for k in fields if k in g} for g in value.get("groups", [])],
        references=[
            {k: r[k] for k in ("ref_uid", "platform", "reason", "avoid", "url") if k in r}
            for r in value.get("references", [])
        ],
    )
