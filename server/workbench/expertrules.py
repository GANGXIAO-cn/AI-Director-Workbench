"""Supply rule text and version evidence to the episode expert; persist its actual verdict."""
import json
import sqlite3
import time
from pathlib import Path

from . import workflow
from .db import connect, transaction, dumps
from .storage import canonical, sha256_bytes, write_atomic
from .executors.base import ExecRequest
from .mediarequests import request_lock, run_call
from .videoreview import MediaCallError

RULES = Path(__file__).resolve().parents[2] / "系统基本规则.md"
SECTION = "### 1.2 专家模式不停顿与独立评定权（仅专家模式）"
SCHEMA = dict(
    type="object",
    properties=dict(action=dict(type="string", enum=["continue", "pause"]), reason=dict(type="string")),
    required=["action", "reason"],
    additionalProperties=False,
)
INSTRUCTION = (
    "你是本集专家。只处理当前成果的版号兜底。请阅读随附基本规则原文、当前成果和导演放行记录，"
    "决定本集继续或暂停等待导演。普通内容意见仍由原制作任务裁决。"
    "continue 或 pause，reason 指明依据、具体成果和版本。决定暂停时说明导演如何处理才能继续。"
)


def rule_text():
    text = RULES.read_text(encoding="utf-8")
    # P1 contains both the permitted local operation and the expert's version limit.
    start = text.index("### 1.1 ")
    return text[start:].split("\n### 1.3 ", 1)[0].strip()


def register(db, eid, stage, subject, ref, label, *, number=None, cid=None, inherited=None):
    """Register the same returned object once, including across restart or folder rotation."""
    where = (eid, stage, subject)
    row = db.execute(
        "SELECT * FROM expert_rule_item WHERE episode_id=? AND stage=? AND subject=? AND ref=?", (*where, ref)
    ).fetchone()
    if row:
        return dict(row)
    if number is None:
        number = db.execute(
            "SELECT coalesce(max(number),0)+1 FROM expert_rule_item WHERE episode_id=? AND stage=? AND subject=?",
            where,
        ).fetchone()[0]
    ident = sha256_bytes(canonical([*where, ref]))
    db.execute(
        "INSERT INTO expert_rule_item(id,episode_id,stage,subject,ref,label,number,cid,inherited) VALUES(?,?,?,?,?,?,?,?,?)",
        (ident, *where, ref, label, number, cid, inherited),
    )
    return dict(db.execute("SELECT * FROM expert_rule_item WHERE id=?", (ident,)).fetchone())


def manuscript(db, vid, cid=None, *, inherit=False):
    prior = db.execute(
        "SELECT * FROM expert_rule_item WHERE ref=? AND subject=(SELECT artifact_id FROM version WHERE id=?)",
        (vid, vid),
    ).fetchone()
    if prior:
        return dict(prior)
    v = db.execute(
        "SELECT v.artifact_id,v.display_no,v.base_id,a.episode_id,a.stage FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE v.id=?",
        (vid,),
    ).fetchone()
    last = db.execute(
        "SELECT i.number,i.id,v.display_no FROM expert_rule_item i JOIN version v ON v.id=i.ref "
        "WHERE v.artifact_id=? AND v.display_no<? ORDER BY v.display_no DESC LIMIT 1",
        (v["artifact_id"], v["display_no"]),
    ).fetchone()
    number = last["number"] + v["display_no"] - last["display_no"] if last else v["display_no"]
    inherited = None
    if inherit and v["base_id"]:
        parent = manuscript(db, v["base_id"])
        number, inherited = parent["number"], parent["inherited"] or parent["id"]
    return register(
        db,
        v["episode_id"],
        v["stage"],
        v["artifact_id"],
        vid,
        workflow.LABELS.get(v["stage"], v["stage"]),
        number=number,
        cid=cid,
        inherited=inherited,
    )


def active_hold(db, eid):
    return db.execute(
        "SELECT * FROM expert_rule_item WHERE episode_id=? AND action='pause' AND released=0 ORDER BY rowid LIMIT 1",
        (eid,),
    ).fetchone()


def release(db, eid, ident, instruction=None):
    # Only a director action addressed to the displayed stop releases that version.
    changed = db.execute(
        "UPDATE expert_rule_item SET released=1 WHERE id=? AND episode_id=? AND action='pause' AND released=0",
        (ident, eid),
    )
    if changed.rowcount:
        db.execute(
            "INSERT INTO expert_rule_release VALUES(?,?,?)",
            (ident, instruction or "导演点击继续，放行当前停点的这一版", time.time()),
        )


def identity(item):
    return dict(stage=item["stage"], subject=item["label"], version=f"R{item['number']:02d}", ref=item["ref"])


def inspect_item(data, item, selection):
    path = data / "workbench.sqlite"
    if item["inherited"]:
        with connect(path) as db:
            item = dict(db.execute("SELECT * FROM expert_rule_item WHERE id=?", (item["inherited"],)).fetchone())
    folder = data / "runs" / "expert-rules" / item["id"]
    with request_lock(folder, "rule", wait=True):
        with connect(path) as db:
            held = active_hold(db, item["episode_id"])
            if held:
                return dict(held)
            saved = db.execute("SELECT * FROM expert_rule_item WHERE id=?", (item["id"],)).fetchone()
            if saved["released"]:
                return None
            material = context(db, item["episode_id"], item["stage"], ref=item["ref"])
            material.update(current=identity(item), releasedByDirector=False)
            basis = sha256_bytes(canonical(material))
            # Returned music travels with the next fine-cut judgment.
            others = []
            if item["stage"] == "finecut":
                others = [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM expert_rule_item WHERE episode_id=? AND "
                        "stage='package' AND subject='music' AND action IS NULL ORDER BY rowid",
                        (item["episode_id"],),
                    )
                ]
            if not others and saved["action"] == "continue" and saved["basis"] == basis:
                return None
        schema = SCHEMA
        instruction = INSTRUCTION
        group = {v["id"]: v for v in [item, *others]}
        if others:
            material["currentResults"] = [dict(identity(v), key=v["id"]) for v in group.values()]
            target = dict(type="string", enum=["", *group])
            schema = dict(
                SCHEMA,
                properties=dict(SCHEMA["properties"], target=target),
                required=["action", "reason", "target"],
            )
            instruction += " 同时核对列出的各项成果。需要暂停时 target 填具体成果 key，全部继续时填空。"
        receipt = folder / sha256_bytes(canonical(material))
        work = receipt / "work"
        work.mkdir(parents=True, exist_ok=True)
        executor, slot, conn = selection()
        write_atomic(receipt / "input.json", canonical(material))
        result_path = receipt / "result.json"
        if result_path.is_file():
            answer = json.loads(result_path.read_bytes())
        else:
            req = ExecRequest(
                "rule-" + item["id"][:16] + "-" + receipt.name[:12],
                "expert_rule",
                "draft",
                instruction + "\n" + dumps(material),
                schema,
                "ephemeral",
                work,
                slot.get("model"),
                slot.get("effort"),
                connection=conn,
            )
            from .videoreview import MediaSubmissionUnknown

            started = time.monotonic()
            try:
                outcome, attempt = run_call(executor, req, error_prefix="专家兜底判断未完成：")
            except MediaSubmissionUnknown as exc:
                exc.rule_workdir = work
                raise
            write_atomic(
                receipt / f"call-{attempt}.json",
                canonical(
                    dict(
                        model=outcome.reported_model,
                        requestedModel=slot.get("model"),
                        elapsedSeconds=time.monotonic() - started,
                        usage=[v for v in outcome.events if isinstance(v, dict) and v.get("usage")],
                    )
                ),
            )
            answer = outcome.structured
        if (
            not isinstance(answer, dict)
            or answer.get("action") not in ("pause", "continue")
            or not isinstance(answer.get("reason"), str)
            or not answer["reason"].strip()
        ):
            raise MediaCallError("专家兜底判断回复无效，保留当前成果并补正原判断")
        over_cap = [v for v in group.values() if v["number"] >= 9 and not v.get("released")]
        if over_cap and answer["action"] == "continue":
            hit = over_cap[0]
            answer = dict(
                answer,
                action="pause",
                reason=f"版号已达 R{hit['number']:02d} 暂停线（未经导演放行，系统强制暂停），等待导演放行",
                **({"target": hit["id"]} if others else {}),
            )
        targets = (
            list(group) if answer["action"] == "continue" else [answer.get("target") if others else item["id"]]
        )
        if any(key not in group for key in targets):
            raise MediaCallError("专家未指明暂停哪一项成果")
        write_atomic(result_path, canonical(answer))
        with transaction(path) as db:
            latest = context(db, item["episode_id"], item["stage"], ref=item["ref"])
            if any(
                latest[key] != material[key]
                for key in ("ruleRevision", "releasedEditions", "directorDecisions", "projectPauseRule")
                if key in latest
            ):
                raise MediaCallError("判断期间规则或导演决定已更新，请按新依据继续核对")
            for key in targets:
                db.execute(
                    "UPDATE expert_rule_item SET action=?,reason=?,basis=? WHERE id=? AND released=0",
                    (answer["action"], answer["reason"], basis, key),
                )
            hold = active_hold(db, item["episode_id"])
            return dict(hold) if hold else None


def stop_message(item):
    return f"专家按版号暂停 · {item['label']} R{item['number']:02d} · {item['reason']}"


def historical_media(data, db, eid, subject):
    """Only persisted production receipts identify an edition from before this ledger."""
    paths = []
    for (did,) in db.execute("SELECT id FROM delivery WHERE episode_id=? ORDER BY rowid", (eid,)):
        folder = data / "video-production" / did
        if not folder.is_dir():
            continue
        if subject.startswith("video:"):
            segment = subject.partition(":")[2]
            source = folder / Path(segment).name
            paths.extend(
                (p, "sha256")
                for pattern in ("round-*/trial.json", "import-*/import.json")
                for p in source.glob(pattern)
            )
        else:
            for cut in folder.glob("finecut*"):
                if not cut.is_dir():
                    continue
                for name in ("encoded.json", "精剪过程/待核验成片.json"):
                    p = cut / name
                    if p.is_file():
                        paths.append((p, "plan" if subject == "plan" else "sha256"))
                p = cut / "render.json"
                if subject == "movie" and p.is_file():
                    paths.append((p, "finalReview.video"))
    for path, key in sorted(paths, key=lambda pair: pair[0].stat().st_mtime_ns):
        value = json.loads(path.read_bytes())
        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if isinstance(value, str) and value:
            yield value


def delegated(db, eid, delivery=None):
    if db.execute(
        "SELECT 1 FROM episode_cooperation WHERE episode_id=? AND mode='expert' "
        "UNION ALL SELECT 1 FROM continuous_run WHERE episode_id=? AND state IN ('running','paused','waiting_external') LIMIT 1",
        (eid, eid),
    ).fetchone():
        return True
    # The artist can use advanced cooperation and still explicitly hand this film to the expert.
    return bool(
        delivery
        and db.execute(
            "SELECT 1 FROM delivery d JOIN continuous_run c ON c.episode_id=d.episode_id "
            "WHERE d.id=? AND (json_extract(c.cursor,'$.deliveryId')=d.id OR "
            "instr(d.command_id,c.id||':deliver:')=1)",
            (delivery,),
        ).fetchone()
    )


def register_media(data, delivery, stage, subject, ref, label, *, number=None, minimum=None):
    # A manual film or a standalone offline renderer has no expert-mode workflow.
    path = data / "workbench.sqlite"
    if not path.is_file():
        return
    with transaction(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='expert_rule_item'").fetchone():
            return
        row = db.execute("SELECT episode_id FROM delivery WHERE id=?", (delivery,)).fetchone()
        if not row or not delegated(db, row[0], delivery):
            return
        if stage in ("finecut", "package") and (stage == "finecut" or subject.startswith("video:")):
            known = db.execute(
                "SELECT 1 FROM expert_rule_item WHERE episode_id=? AND stage=? AND subject=?",
                (row[0], stage, subject),
            ).fetchone()
            if not known:
                for old in historical_media(data, db, row[0], subject):
                    register(db, row[0], stage, subject, old, label)
        if minimum is not None:
            next_number = db.execute(
                "SELECT coalesce(max(number),0)+1 FROM expert_rule_item WHERE episode_id=? "
                "AND stage=? AND subject=?",
                (row[0], stage, subject),
            ).fetchone()[0]
            number = max(minimum, next_number)
        item = register(db, row[0], stage, subject, ref, label, number=number)
        db.execute("INSERT OR IGNORE INTO expert_rule_media VALUES(?,?)", (delivery, item["id"]))
        return item


def media_editions(data, delivery):
    path = data / "workbench.sqlite"
    if not path.is_file():
        return {}
    with connect(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='expert_rule_media'").fetchone():
            return {}
        return {
            subject: f"R{number:02d}"
            for subject, number in db.execute(
                "SELECT i.subject,max(i.number) FROM expert_rule_media m JOIN expert_rule_item i ON i.id=m.item_id "
                "WHERE m.delivery=? AND i.stage IN ('finecut','package') GROUP BY i.subject",
                (delivery,),
            )
        }


def media_item(data, delivery, stage, subject, ref, label, *, number=None):
    item = register_media(data, delivery, stage, subject, ref, label, number=number)
    if not item:
        return
    from .videosegment import episode_expert

    def selection():
        executor, slot, connection, _ = episode_expert(
            data, delivery, "expert", "finecut" if stage == "finecut" else "package"
        )
        return executor, slot, connection

    hold = inspect_item(data, item, selection)
    if hold:
        from .cloudtask import PollInterrupted

        raise PollInterrupted(stop_message(hold))
    return identity(item)


def context(db, eid, stage, *, ref=None):
    """Evidence for the ordinary expert request. Historical releases are explicitly scoped."""
    from . import productfacts

    rules = rule_text()
    current = None
    upstream = None
    if ref:
        found = db.execute(
            "SELECT stage,label,number,ref,released FROM expert_rule_item WHERE episode_id=? AND ref=? ORDER BY (stage=?) DESC",
            (eid, ref, stage),
        ).fetchone()
        if not found:
            found = db.execute(
                "SELECT a.stage,a.stage AS label,v.display_no AS number,v.id AS ref,0 AS released "
                "FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE v.id=? AND a.episode_id=?",
                (ref, eid),
            ).fetchone()
        if found:
            current = dict(found)
            current["version"] = f"R{found['number']:02d}"
            if found["stage"] != stage:
                upstream, current = current, None
    decisions = [
        dict(r)
        for r in db.execute(
            "SELECT code,text,origin_stage,scope_kind,scope_value FROM director_decision "
            "WHERE episode_id=? AND state='active' ORDER BY rowid",
            (eid,),
        )
    ]
    releases = [
        dict(r)
        for r in db.execute(
            "SELECT i.stage,i.label,i.subject,i.number,i.ref,r.instruction,r.released_at FROM expert_rule_item i LEFT JOIN expert_rule_release r ON r.item_id=i.id WHERE i.episode_id=? AND i.released=1 ORDER BY i.rowid",
            (eid,),
        )
    ]
    value = dict(
        ruleSource=RULES.name,
        ruleRevision=sha256_bytes(rules.encode()),
        rule=rules,
        episode=dict(db.execute("SELECT display_code,title FROM episode WHERE id=?", (eid,)).fetchone()),
        currentStage=stage,
        upstreamReference=upstream,
        current=current,
        directorDecisions=decisions,
        releasedEditions=releases,
    )
    if stage in ("assets", "asset_design") and productfacts.enabled(db, eid):
        value["projectPauseRule"] = productfacts.pause_rule()
    return value


def media_hold(data, delivery, *, expected=None, instruction=None):
    """Read or explicitly release the episode stop, including from another production panel."""
    path = data / "workbench.sqlite"
    if not path.is_file():
        return None
    with transaction(path) if expected else connect(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='expert_rule_item'").fetchone():
            return None
        row = db.execute("SELECT episode_id FROM delivery WHERE id=?", (delivery,)).fetchone()
        hold = active_hold(db, row[0]) if row else None
        if expected:
            if not hold or hold["id"] != expected:
                raise ValueError("停点已变化，请刷新并核对当前成果")
            release(db, row[0], expected, instruction)
        return dict(id=hold["id"], message=stop_message(hold)) if hold else None


def media_context(data, delivery, stage):
    path = data / "workbench.sqlite"
    if path.is_file():
        with connect(path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='expert_rule_item'").fetchone():
                return None
            row = db.execute("SELECT episode_id FROM delivery WHERE id=?", (delivery,)).fetchone()
            if row and delegated(db, row[0], delivery):
                return context(db, row[0], stage)


def check_media_hold(data, delivery):
    held = media_hold(data, delivery)
    if held:
        from .cloudtask import PollInterrupted

        raise PollInterrupted(held["message"])


def record_media_decision(data, delivery, item, verdict, prompt):
    action = "pause" if verdict["action"] == "按版号暂停" else "continue"
    with transaction(data / "workbench.sqlite") as db:
        db.execute(
            "UPDATE expert_rule_item SET basis=?,action=?,reason=? WHERE id=? AND released=0",
            (sha256_bytes(prompt.encode()), action, verdict["reason"], item["id"]),
        )
    check_media_hold(data, delivery)


def held_deliveries(data):
    path = data / "workbench.sqlite"
    if path.is_file():
        with connect(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='expert_rule_item'").fetchone():
                return {
                    r[0]
                    for r in db.execute(
                        "SELECT d.id FROM delivery d JOIN expert_rule_item i "
                        "ON i.episode_id=d.episode_id WHERE i.action='pause' AND i.released=0"
                    )
                }
    return set()


def inspect_imports(data, delivery):
    queue_path = data / "video-production" / "queue.sqlite"
    if not queue_path.is_file():
        return None
    with sqlite3.connect(queue_path.as_uri() + "?mode=ro", uri=True) as db:
        adopted = db.execute(
            "SELECT segment,adopted FROM job WHERE delivery=? AND adopted IS NOT NULL", (delivery,)
        ).fetchall()
    from .cloudtask import PollInterrupted

    for segment, folder in adopted:
        receipt = data / folder / "import.json"
        if receipt.is_file():
            ref = json.loads(receipt.read_bytes())["sha256"]
            try:
                media_item(data, delivery, "package", "video:" + segment, ref, "12 分段视频 " + segment)
            except PollInterrupted:
                return media_hold(data, delivery)
    return None


def image_result(db, eid, stage, subject, ref, label, cid):
    if (
        stage in ("assets", "plan")
        and not db.execute(
            "SELECT 1 FROM expert_rule_item WHERE episode_id=? " "AND stage=? AND subject=?", (eid, stage, subject)
        ).fetchone()
    ):
        if stage == "assets":
            prior = db.execute(
                "SELECT r.asset_version_id FROM image_request r JOIN asset_need_candidate c "
                "ON c.version_id=r.asset_version_id JOIN asset_need n ON n.id=c.need_id "
                "WHERE n.episode_id=? AND n.need_key=? AND r.state='succeeded' ORDER BY r.ended_at,r.rowid",
                (eid, subject),
            )
        else:
            prior = db.execute(
                "SELECT r.asset_version_id FROM image_request r JOIN image_batch b ON b.id=r.batch_id "
                "JOIN json_each(b.spec,'$.items') i ON CAST(i.key AS INTEGER)+1=r.ordinal "
                "WHERE b.episode_id=? AND r.state='succeeded' AND json_extract(i.value,'$.target.grid')=1 "
                "AND json_extract(i.value,'$.segments[0]')=? ORDER BY r.ended_at,r.rowid",
                (eid, subject.removeprefix("grid:")),
            )
        for (vid,) in prior.fetchall():
            if vid == ref:
                break
            register(db, eid, stage, subject, vid, label)
    return register(db, eid, stage, subject, ref, label, cid=cid)
