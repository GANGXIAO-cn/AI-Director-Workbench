"""Model selections for the two production pages and their workers."""
import json

from .errors import NotFound, Rejected


class SelectionChanged(Exception):
    """A different writer was saved while preparing an unsent request."""


def settings_key(episode_id, stage):
    if stage not in ("package", "finecut"):
        raise Rejected("请选择视频与配乐或精剪阶段")
    return f"film-executors:{episode_id}:{stage}"


def creation_role(db, task, purpose, run_id):
    role = json.loads(task["executor_plan"]).get("creationRole")
    if role:
        return role
    # Earlier comparison jobs recorded the author only in the candidate list.
    if run_id and task["stage"] == "story" and purpose == "revise":
        candidate = db.execute("SELECT side FROM story_candidate WHERE run_id=?", (run_id,)).fetchone()
        if candidate and candidate[0] == "B":
            return "review"
    return "create"


def saved_roles(db, episode_id):
    """Only explicitly changed roles supersede previously queued task selections."""
    rec = db.execute("SELECT k.executor_plan, a.value FROM kickoff k JOIN app_setting a "
                     "ON a.key='episode-role-scope:' || k.episode_id WHERE k.episode_id=?", (episode_id,)).fetchone()
    if not rec:
        pending = db.execute("SELECT value FROM app_setting WHERE key=?", ('kickoff-roles:' + episode_id,)).fetchone()
        return json.loads(pending[0]) if pending else {}
    plan = json.loads(rec[0])
    return {role:plan[role] for role in json.loads(rec[1]) if role in plan}


def save_role(db, episode_id, role, slot):
    key = 'episode-role-scope:' + episode_id
    updated = db.execute("UPDATE kickoff SET executor_plan=json_set(executor_plan,?,json(?)) WHERE episode_id=?",
                         ('$.' + role, json.dumps(slot), episode_id))
    if not updated.rowcount:
        pending = db.execute("SELECT 1 FROM continuous_run WHERE episode_id=? AND json_extract(cursor,'$.phase')='kickoff'",
                             (episode_id,)).fetchone()
        if not pending:
            raise NotFound("本集尚未开工")
        db.execute("INSERT INTO app_setting(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE "
                   "SET value=json_set(app_setting.value,?,json(?))",
                   ('kickoff-roles:' + episode_id, json.dumps({role:slot}), '$.' + role, json.dumps(slot)))
    db.execute("INSERT INTO app_setting(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE "
               "SET value=json_set(app_setting.value,?,1)", (key,json.dumps({role:1}),'$.' + role))
    return slot


def inherit_saved_roles(db):
    """Recover the latest recorded director selection for installations with per-page settings."""
    from .storage import canonical, sha256_bytes
    records = {r[0]:(r[1],r[2]) for r in db.execute(
        "SELECT payload_hash,created_at,rowid FROM command WHERE kind IN ('save_stage_executor','save_film_executor') ORDER BY created_at,rowid")}
    choices = {}
    candidates = {}

    def consider(eid, role, slot, payload):
        if role not in ("create", "review"):
            return
        candidates.setdefault((eid, role), {})[canonical(slot)] = slot
        stamp = records.get(sha256_bytes(canonical(payload)))
        if stamp and ((eid,role) not in choices or stamp > choices[eid,role][0]):
            choices[eid,role] = (stamp,slot)

    for eid,aid,role,raw in db.execute("SELECT s.episode_id,a.id,s.role,s.selection FROM stage_executor s "
                                      "JOIN artifact a ON a.episode_id=s.episode_id AND a.stage=s.stage"):
        slot = json.loads(raw)
        consider(eid,role,slot,dict(artifact=aid,role=role,slot=slot))
    for key,raw in db.execute("SELECT key,value FROM app_setting WHERE key LIKE 'film-executors:%'"):
        _, eid, _ = key.split(':',2)
        for role,slot in json.loads(raw).items():
            if role in ('create','review'):
                consider(eid,role,slot,[key,role,slot])
    for (eid, role), alternatives in candidates.items():
        if role in saved_roles(db, eid):
            continue
        kickoff = db.execute("SELECT executor_plan FROM kickoff WHERE episode_id=?", (eid,)).fetchone()
        if not kickoff:
            continue
        if (eid, role) in choices:
            slot = choices[eid, role][1]
        elif len(alternatives) == 1:
            slot = next(iter(alternatives.values()))
        else:
            # Old saves without receipts have no reliable cross-page ordering.
            slot = json.loads(kickoff[0]).get(role)
        if slot:
            save_role(db, eid, role, slot)


def selections(db, episode_id, stage):
    key = settings_key(episode_id, stage)
    kickoff = db.execute("SELECT executor_plan FROM kickoff WHERE episode_id=?", (episode_id,)).fetchone()
    if not kickoff:
        raise NotFound("本集尚未开工")
    plan = json.loads(kickoff[0])
    settings = {k: json.loads(v) for k, v in db.execute(
        "SELECT key,value FROM app_setting WHERE key IN (?,?)", ("executor-defaults", key))}
    defaults = settings.get("executor-defaults", {})
    result = {role: plan.get(role) or defaults.get(role) or {"provider": "codex"}
              for role in ("create", "review")}
    result["expert"] = plan.get("expert") or defaults.get("expert") or result["create"]
    if stage == "package":
        # Before the video page had its own selector, rewrites followed the 09 writer.
        writer = db.execute("SELECT selection FROM stage_executor WHERE episode_id=? "
                            "AND stage='prompts' AND role='create'", (episode_id,)).fetchone()
        if writer:
            result["create"] = json.loads(writer[0])
    return {**result, **settings.get(key, {}), **saved_roles(db, episode_id)}
