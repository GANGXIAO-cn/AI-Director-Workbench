"""Private story metadata. Only adopted, matching versions can reach a local ZIP."""
import json

from .db import dumps
from .stressrepairs import adopted


INSTRUCTION = (
    '另在本次判断对象内附 creative，示例格式为 {"form":"短篇","label":"局面失控",'
    '"mechanism":"一句话写冲突如何推进","basis":"具体动作和后果","summary":"故事短摘要"}。'
    '只依据本作剧情，不看运营成绩。后果不断扩大迫使角色补救归局面失控，'
    '主动改变装置、布局或做法推进冲突归主动改造，其余归其他。混合故事看主要推动力。'
    '按叙事结构判断篇幅（短篇或长篇），不按秒数猜。每项用中文且不超过200字。'
    '无法判断填 null，不作为过审条件，不写进正文、意见或制作提醒。'
)
RULING = ' 采用时在同一对象中登记本版剧本创意。' + INSTRUCTION


def model_schema(schema):
    fields = {key: {"type": "string"} for key in ("form", "label", "mechanism", "basis", "summary")}
    card = dict(type="object", properties=fields, required=list(fields), additionalProperties=False)
    return dict(schema, properties=dict(schema["properties"], creative={"anyOf": [card, {"type": "null"}]}),
                required=[*schema["required"], "creative"])


def clean(raw, form=None):
    if not isinstance(raw, dict):
        return None
    values = {}
    for key in ("form", "label", "mechanism", "basis", "summary"):
        value = raw.get(key)
        if isinstance(value, str) and 0 < len(value.strip()) <= 200:
            values[key] = value.strip()
    if form in ("短篇", "长篇"):
        values["form"] = form
    if (values.get("label") not in ("局面失控", "主动改造", "其他")
            or values.get("form") not in ("短篇", "长篇")
            or not values.get("mechanism") or not values.get("basis")):
        return None
    return values


def project(db, eid):
    row = db.execute("SELECT e.project_id FROM episode e JOIN project p ON e.project_id=p.id "
                     "WHERE e.id=? AND p.config_id='puggy'", (eid,)).fetchone()
    return row[0] if row else None


def skipped(db, eid):
    return bool(db.execute("SELECT 1 FROM optional_stage_choice WHERE episode_id=? AND stage='stress' "
                           "AND reason<>''", (eid,)).fetchone())


def get(db, pid, subject):
    row = db.execute("SELECT body FROM sp_creative WHERE project_id=? AND subject=?", (pid, subject)).fetchone()
    return json.loads(row[0]) if row else None


def put(db, pid, subject, value):
    if value:
        db.execute("INSERT OR IGNORE INTO sp_creative(project_id,subject,body) VALUES(?,?,?)",
                   (pid, subject, dumps(value)))


def manual_request(db, task, purpose, header):
    """Capture the basis before dispatch. Continuous production uses its existing expert decision."""
    stage, eid = task["stage"], task["episode_id"]
    if not (stage == "script" and purpose == "review" and skipped(db, eid)
            or stage == "stress" and purpose in ("create", "revise", "parallel")):
        return None
    if header.get("stageDialogue") or header.get("repairStep") or not project(db, eid):
        return None
    if db.execute("SELECT 1 FROM continuous_run WHERE episode_id=? AND state IN "
                  "('running','paused','waiting_external')", (eid,)).fetchone():
        return None
    return header.get("reviewedVersionId") if stage == "script" else adopted(db, eid).get("script")


def key(script, report):
    return f"script:{script}:{report or 'skip'}"


def record(db, eid, script, report, raw):
    pid = project(db, eid)
    if not pid or not script:
        return
    source = db.execute("SELECT json_extract(t.runtime,'$.form'),s.summary FROM kickoff k "
                        "LEFT JOIN topic_runtime t ON t.topic_id=k.topic_id LEFT JOIN topic o ON o.id=k.topic_id "
                        "LEFT JOIN topic_summary s ON s.topic_code=o.code AND s.project_id=o.project_id "
                        "WHERE k.episode_id=?", (eid,)).fetchone()
    card = clean(raw, source[0] if source else None)
    if card:
        if source and source[1] and len(source[1]) <= 200:
            card.setdefault("summary", source[1])
        put(db, pid, key(script, report), card)


def on_adopt(wb, db, art, vid, gate, cid):
    stage, eid = art["stage"], art["episode_id"]
    if stage not in ("script", "stress", "publish") or not project(db, eid):
        return
    versions = adopted(db, eid)
    script = versions.get("script")
    report = None if skipped(db, eid) else versions.get("stress")
    pid = art["project_id"]
    if stage == "publish":
        if script and (report or skipped(db, eid)) and (not report or not wb._stress_blockers(db, eid)):
            card = get(db, pid, key(script, report))
            if card:
                put(db, pid, "publish:" + vid, dict(script=script, report=report, card=card))
        return
    if stage == "script" and not skipped(db, eid) or stage == "stress" and report != vid:
        return
    if cid:
        row = db.execute("SELECT detail FROM ai_decision WHERE continuous_id=? AND ref=? AND stage=? "
                         "AND kind='expert_judgment' AND reverted_at IS NULL ORDER BY rowid DESC LIMIT 1",
                         (cid, vid, stage)).fetchone()
        detail = json.loads(row[0]) if row else {}
        if detail.get("decision") == "adopt" and detail.get("creativeScript") == script:
            record(db, eid, script, report, detail.get("creative"))
    else:
        if stage == "script":
            review_id = (gate.get("review") or {}).get("id")
            row = db.execute("SELECT run_id FROM review WHERE id=? AND version_id=?", (review_id, vid)).fetchone()
        else:
            row = db.execute("SELECT source_run_id FROM version WHERE id=?", (vid,)).fetchone()
        candidate = get(db, pid, "run:" + row[0]) if row and row[0] else None
        if candidate and candidate["script"] == script:
            record(db, eid, script, report, candidate["card"])


def for_publish(db, pid, publish, versions=None):
    frozen = get(db, pid, "publish:" + publish) if publish else None
    if not frozen:
        return None
    if versions is not None and (versions.get("script") != frozen["script"]
                                 or versions.get("stress") != frozen["report"]):
        return None
    return clean(frozen["card"])
