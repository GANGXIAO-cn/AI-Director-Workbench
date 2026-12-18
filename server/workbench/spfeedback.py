"""Manual, project-scoped retrieval of prepared V2 research results only."""
from datetime import datetime
import json
import math
from pathlib import Path
import re
import threading
from zoneinfo import ZoneInfo

import httpx
from jsonschema import Draft202012Validator

from . import spworks
from .db import connect, transaction, dumps
from .errors import Rejected, row

BASE = "https://socpub.puggyroom.com/api/feedback/projects/" + spworks.PROJECT + "/v2"
TZ = ZoneInfo("Asia/Shanghai")
CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
FORMAT = "weights-1"
ACCEPT = "application/vnd.socialpublisher.weights+json"
WEIGHTS = Draft202012Validator(json.loads((CONTRACTS / "socialpublisher-weights.v1.schema.json").read_text()))
STATUS, RESULT = (
    Draft202012Validator(json.loads((CONTRACTS / f"socialpublisher-{kind}.v2.schema.json").read_text()))
    for kind in ("status", "result")
)


def now():
    return datetime.now(TZ).isoformat()


def today():
    return datetime.now(TZ).date().isoformat()


def token_name(pid):
    return "ADW_SP_READ_V2_" + spworks.digest([pid, spworks.PROJECT]).upper()


def save_token(wb, pid, token):
    if not re.fullmatch(r"sp2_[a-zA-Z0-9_-]{43}", token):
        raise Rejected("请填写发布系统生成的 V2 项目读取授权")
    wb.credentials.set(token_name(pid), token)


class Withdrawn(Exception):
    pass


def fetch(token, path):
    if not re.fullmatch(r"/(?:status|versions/[1-9][0-9]*)", path):
        raise Rejected("未知的反馈读取地址")
    headers = {"Authorization": "Bearer " + token}
    if path.startswith("/versions/"):
        headers["Accept"] = ACCEPT
    response = httpx.get(
        BASE + path, headers=headers, timeout=30, follow_redirects=False
    )
    if response.status_code == 410 and path.startswith("/versions/"):
        raise Withdrawn()
    if response.status_code in (401, 403) or response.is_redirect:
        raise Rejected("无法读取建议，请核对本项目的 V2 读取授权")
    if response.status_code == 404:
        raise Rejected("发布端尚未提供此版本的选题建议，请稍后重试")
    if response.status_code != 200:
        raise Rejected(f"反馈暂不可用（{response.status_code}），请稍后重试")
    try:
        return response.json(), response.headers.get("etag")
    except ValueError:
        raise Rejected("站点未返回选题建议，请核对读取授权") from None


def valid_time(value):
    try:
        if datetime.fromisoformat(value).tzinfo is not None:
            return
    except (TypeError, ValueError):
        pass
    raise Rejected("反馈日期缺少时区或无法识别")


def validate_status(data):
    if not STATUS.is_valid(data) or data["project_id"] != spworks.PROJECT:
        raise Rejected("反馈状态的项目或格式不符")
    version, floor = data["version"], data["invalid_through"]
    if (
        type(floor) is not int
        or floor > 2**63 - 1
        or (version is not None and (type(version) is not int or version > 2**63 - 1))
        or (data["status"] == "ready") != (version is not None)
    ):
        raise Rejected("无法确认反馈版本")
    scopes = set()
    for item in data["freshness"]:
        if item["scope"] in scopes:
            raise Rejected("反馈日期重复")
        scopes.add(item["scope"])
        if item["available_through"] is not None:
            valid_time(item["available_through"])


def validate(body, version):
    if (not WEIGHTS.is_valid(body) or body["project_id"] != spworks.PROJECT
            or type(body["version"]) is not int or body["version"] != version):
        raise Rejected("权重格式、项目或版本不符，已保留本地记录")
    valid_time(body["generated_at"])
    works = set()
    for work in body["works"]:
        uid = work["work_uid"]
        if uid in works:
            raise Rejected("作品编号重复")
        works.add(uid)
        seen = set()
        for item in work["outcomes"]:
            key = item["scope"], item["window"]
            weight = item["weight"]
            if (key in seen or (weight is None) != (item["state"] == "unavailable")
                    or (weight is not None and not math.isfinite(weight))):
                raise Rejected("单片权重重复或状态不符")
            seen.add(key)
    seen = set()
    for d in body["directions"]:
        key = tuple(d[k] for k in ("scope","window","series","purpose","form","band_start_sec")) + tuple(d["labels"])
        state, weight = d["state"], d["weight"]
        if (key in seen or (state == "insufficient" and weight is not None)
                or (state == "neutral" and weight != 0)
                or (state == "signal" and (not weight or not math.isfinite(weight)))):
            raise Rejected("方向权重重复或状态不符")
        seen.add(key)


def remember(db, pid, body):
    # Presence precedes score filtering. Never copy the old result text.
    db.executemany("INSERT OR IGNORE INTO sp_received VALUES(?,?,?)",
                   ((pid, spworks.PROJECT, w["work_uid"]) for w in body["works"] if w["outcomes"]))


def backfill(db, *, source=None):
    history = source if source is not None else db
    for (pid,) in db.execute("SELECT project_id FROM sp_binding WHERE remote=?", (spworks.PROJECT,)):
        key = "sp-received-migrated:" + pid
        if db.execute("SELECT 1 FROM app_setting WHERE key=?", (key,)).fetchone():
            continue
        rec = cached(history, pid)
        if rec.get("body") and rec["version"] > rec["invalid_through"]:
            body = json.loads(rec["body"])
            if (body.get("project_id") == spworks.PROJECT and body.get("version") == rec["version"]
                    and (RESULT.is_valid(body) or WEIGHTS.is_valid(body))):
                remember(db, pid, body)
        for (raw,) in history.execute("""SELECT s.evidence FROM sp_research s JOIN free_turn t ON t.id=s.turn
                JOIN topic_research r ON r.thread_id=t.thread_id
                WHERE s.project_id=? AND r.project_id=?""", (pid,pid)):
            data = json.loads(raw)
            if data.get("version") and data.get("schema_version") in ("2.0", FORMAT):
                validator = RESULT if data["schema_version"] == "2.0" else WEIGHTS
                shape = validator.schema["properties"]["works"]["items"]
                for w in data.get("works", []):
                    record = {k:w.get(k) for k in ("work_uid","outcomes")}
                    if Draft202012Validator(shape).is_valid(record):
                        remember(db, pid, {"works":[record]})
        db.execute("INSERT INTO app_setting VALUES(?,?)", (key, "true"))


def received_sources(db, pid):
    return {r[0] for r in db.execute("""SELECT w.source FROM sp_received r
            JOIN sp_work w ON w.project_id=r.project_id AND w.uid=r.work
            JOIN sp_binding b ON b.project_id=r.project_id AND b.remote=r.remote
            WHERE r.project_id=? AND r.remote=?""", (pid,spworks.PROJECT))}


def cached(db, pid):
    rec = db.execute(
        "SELECT * FROM sp_feedback_v2 WHERE project_id=? AND remote=?", (pid, spworks.PROJECT)
    ).fetchone()
    return dict(rec) if rec else {}


def usable(rec):
    return bool(rec and rec["version"] and rec["version"] > rec["invalid_through"] and rec["body"]
                and json.loads(rec["body"]).get("schema_version") == FORMAT)


def snapshot(wb, pid):
    with connect(wb.db_path) as db:
        rec = cached(db, pid)
    if usable(rec):
        return dict(version=rec["version"], body=rec["body"])
    return None


def sync(wb, pid, progress):
    with connect(wb.db_path) as db:
        if not spworks.bound(db, pid):
            raise Rejected("项目尚未绑定")
    token = wb.credentials.get(token_name(pid))
    if not token:
        raise Rejected("请先配置项目读取授权")
    def check_binding(db):
        if not spworks.bound(db, pid) or wb.credentials.get(token_name(pid)) != token:
            raise Rejected("绑定或读取授权已改变，请重新同步")

    progress("检查版本")
    started = now()
    status, _ = fetch(token, "/status")
    validate_status(status)
    version = status["version"]
    # A withdrawal must survive a subsequent failed download. Never move the floor backwards.
    with transaction(wb.db_path) as db:
        check_binding(db)
        backfill(db)
        current = cached(db, pid)
        if current and ((version and version < (current["version"] or 0)) or
                        current["checked_at"] > started):
            db.execute("UPDATE sp_feedback_v2 SET invalid_through=max(invalid_through,?) WHERE project_id=?",
                       (status["invalid_through"], pid))
            return "本地版本较新，已忽略旧结果"
        db.execute(
            """INSERT INTO sp_feedback_v2(project_id,remote,invalid_through,latest,checked_at)
            VALUES(?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET
            invalid_through=max(invalid_through,excluded.invalid_through),
            latest=excluded.latest,checked_at=excluded.checked_at""",
            (pid, spworks.PROJECT, status["invalid_through"], dumps(status), started),
        )
        rec = cached(db, pid)
        if version is None:
            return "尚无可用新版，稍后可重试"
        if usable(rec) and version == rec["version"]:
            db.execute(
                "UPDATE sp_feedback_v2 SET freshness=? WHERE project_id=?", (dumps(status["freshness"]), pid)
            )
            return "已检查，无新版"
    if version <= rec["invalid_through"] or (rec["version"] and version < rec["version"]):
        raise Rejected("返回的版本已失效或过旧，请重新检查")
    progress("下载选题建议")
    try:
        body, _ = fetch(token, f"/versions/{version}")
    except Withdrawn:
        with transaction(wb.db_path) as db:
            check_binding(db)
            db.execute(
                "UPDATE sp_feedback_v2 SET invalid_through=max(invalid_through,?) WHERE project_id=?",
                (version, pid),
            )
        raise Rejected("该版已撤出，请稍后重新检查") from None
    validate(body, version)
    progress("保存选题建议")
    with transaction(wb.db_path) as db:
        check_binding(db)
        saved = db.execute(
            """UPDATE sp_feedback_v2 SET version=?,body=?,freshness=?,synced_at=?
            WHERE project_id=? AND remote=? AND invalid_through<? AND coalesce(version,0)<=?
            AND checked_at=?""",
            (
                version,
                dumps(body),
                dumps(status["freshness"]),
                now(),
                pid,
                spworks.PROJECT,
                version,
                version,
                rec["checked_at"],
            ),
        )
        if not saved.rowcount:
            raise Rejected("检查期间版本发生变化，请重新检查")
        remember(db, pid, body)
    return "已更新"


class Tasks:
    def __init__(self, wb):
        self.wb = wb
        self.lock = threading.Lock()
        self.jobs = {}

    def start(self, pid):
        with self.lock:
            if self.jobs.get(pid, {}).get("busy"):
                return self.jobs[pid]
            self.jobs[pid] = dict(busy=True, message="检查版本")
            threading.Thread(target=self.run, args=(pid,), daemon=True, name="sp-feedback").start()
            return self.jobs[pid]

    def run(self, pid):
        def progress(message):
            with self.lock:
                self.jobs[pid] = dict(busy=True, message=message)

        try:
            message = sync(self.wb, pid, progress)
            failed = False
        except Exception as exc:
            failed = True
            message = str(exc) if isinstance(exc, Rejected) else "同步中断或数据格式异常，保留上次完整结果，请重试"
        with self.lock:
            self.jobs[pid] = dict(busy=False, message=message, failed=failed)

    def view(self, pid):
        wb = self.wb
        with connect(wb.db_path) as db:
            enabled = row(db, "SELECT config_id FROM project WHERE id=?", pid)["config_id"] == "puggy"
            if not enabled or not spworks.bound(db, pid):
                return dict(enabled=enabled, bound=False)
            rec = cached(db, pid)
            info = json.loads(rec["body"]) if usable(rec) else {}
            linked = {r[0] for r in db.execute("SELECT uid FROM sp_work WHERE project_id=?", (pid,))}
            works = info.get("works", [])
        with self.lock:
            job = self.jobs.get(pid, {})
        latest = json.loads(rec["latest"]) if rec else {}
        checked = rec.get("checked_at")
        active = usable(rec)
        version = rec["version"] if active else None
        withdrawn = bool(rec and rec["invalid_through"] and not active)
        remind = not checked or checked[:10] != today() or latest.get("version") != version or withdrawn
        return dict(
            enabled=True,
            bound=True,
            authorized=bool(wb.credentials.get(token_name(pid))),
            remind=remind and wb.get_setting("sp-v2-later:" + pid) != today(),
            workCount=len(works), pendingCount=sum(w["work_uid"] not in linked for w in works),
            ruleVersion=info.get("rule_version"), checkedAt=checked,
            latest=latest,
            version=version,
            withdrawn=withdrawn,
            freshness=json.loads(rec["freshness"]) if active else [],
            syncedAt=rec["synced_at"] if active else None,
            job=job,
        )
