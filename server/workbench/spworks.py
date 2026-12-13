"""Stable publishing identities. All writes use the caller's transaction."""
import hashlib
import json
import re
from uuid import uuid4
from pathlib import Path

from .db import dumps
from .errors import Conflict, Rejected, row

PROJECT = "puggy-room"


def digest(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def bound(db, pid):
    return bool(
        db.execute("SELECT 1 FROM sp_binding WHERE project_id=? AND remote=?", (pid, PROJECT)).fetchone()
    )


def bind(db, pid):
    if row(db, "SELECT config_id FROM project WHERE id=?", pid)["config_id"] != "puggy":
        raise Rejected("本期仅支持 PUGGY ROOM 日常项目")
    if not bound(db, pid):
        if db.execute("SELECT 1 FROM sp_binding WHERE remote=?", (PROJECT,)).fetchone():
            raise Conflict("发布项目已经绑定其他本机项目")
        db.execute("INSERT INTO sp_binding VALUES(?,?)", (pid, PROJECT))


LEGACY_SOURCES = frozenset(
    json.loads((Path(__file__).resolve().parents[2] / "contracts/legacy-production-sources.json").read_text())
)


def identity(db, pid, source, topic=None, *, saved=None, historical=False):
    if not bound(db, pid):
        return None
    old = db.execute("SELECT uid FROM sp_work WHERE project_id=? AND source=?", (pid, source)).fetchone()
    if old:
        if saved and old[0] != saved:
            raise Conflict("制作记录与作品号不一致")
        return old[0]
    if historical and not saved and source.startswith("episode:"):
        # Only exact, pre-identified production sources await a one-time identity match.
        # A new episode made from the same topic is an independent work.
        if digest([pid, source]) in LEGACY_SOURCES:
            raise Conflict("这部旧作尚未核对作品号，请先关联历史作品，原成片仍可下载")
    uid = saved or uuid4().hex
    if db.execute("SELECT 1 FROM sp_work WHERE project_id=? AND uid=?", (pid, uid)).fetchone():
        raise Conflict("该作品号已关联其他来源")
    db.execute("INSERT INTO sp_work VALUES(?,?,?,?)", (pid, uid, topic, source))
    return uid


def edition(db, pid, work, sha, size):
    prior = db.execute(
        "SELECT uid FROM sp_edition WHERE project_id=? AND work=? AND digest=? AND size=?",
        (pid, work, sha, size),
    ).fetchone()
    if prior:
        return prior[0]
    uid = uuid4().hex
    db.execute("INSERT INTO sp_edition VALUES(?,?,?,?,?)", (pid, work, uid, sha, size))
    return uid


def mapping(db, pid, data, *, apply=False):
    """Pure preview unless explicitly applied. A conflict prevents partial association."""
    if data.get("project_id") != PROJECT or not bound(db, pid):
        raise Rejected("请核对本机项目与发布项目的绑定")
    if set(data) != {"project_id", "batch", "works"}:
        raise Rejected("请使用仅含作品和成片版本的精简映射")
    batch = data.get("batch")
    if not isinstance(batch, str) or not batch or not isinstance(data.get("works"), list):
        raise Rejected("历史映射缺少批次或作品列表")
    stamp = digest(data)
    old = db.execute("SELECT digest FROM sp_import WHERE project_id=? AND batch=?", (pid, batch)).fetchone()
    pending, conflicts, counts = [], [], {}
    seen = set()

    def check(table, values, keys, label):
        match = False
        for fields, params in keys:
            key = (table, fields, params)
            if key in seen:
                conflicts.append(label + " 在文件中重复")
            seen.add(key)
            record = db.execute(
                f"SELECT * FROM {table} WHERE project_id=? AND {fields}", (pid, *params)
            ).fetchone()
            if record:
                # Identical links from another batch retain their first audit trail.
                if tuple(record)[: len(values)] != values:
                    conflicts.append(label + " 与本机登记冲突")
                match = True
        stat = counts.setdefault(table, dict(total=0, existing=0, new=0))
        stat["total"] += 1
        stat["existing" if match else "new"] += 1
        if not match:
            pending.append((table, values))

    def ident(value):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
            raise Rejected("映射编号必须是有效文本")
        return value

    for w in data["works"]:
        if (
            not isinstance(w, dict)
            or set(w) != {"work_uid", "topic_id", "topic_code", "episode_id", "episode_code", "versions"}
            or not isinstance(w["versions"], list)
        ):
            raise Rejected("请核对精简映射中的作品来源和成片版本")
        uid, topic, eid = ident(w["work_uid"]), ident(w["topic_id"]), w["episode_id"]
        label = w["topic_code"]
        t = db.execute(
            "SELECT code,episode_id FROM topic WHERE project_id=? AND id=?", (pid, topic)
        ).fetchone()
        if eid is not None:
            ident(eid)
        if not isinstance(label, str):
            raise Rejected("选题号或剧集编号无效")
        if not t or tuple(t) != (label, eid):
            conflicts.append(label + " 选题不存在或关联不一致")
        if (
            eid
            and not db.execute(
                "SELECT 1 FROM episode WHERE id=? AND project_id=? AND display_code=?",
                (eid, pid, w["episode_code"]),
            ).fetchone()
        ):
            conflicts.append(label + " 剧集无法确认")
        source = "episode:" + eid if eid else "history:" + topic
        check("sp_work", (pid, uid, topic, source), [("uid=?", (uid,)), ("source=?", (source,))], label)
        if not w["versions"]:
            raise Rejected("映射缺少版本")
        for v in w["versions"]:
            if not isinstance(v, dict) or set(v) != {"version_uid", "sha256", "bytes"}:
                raise Rejected("请使用精简映射，不接收发布目标、平台账号或视频号")
            vid, sha, size = ident(v["version_uid"]), v["sha256"], v["bytes"]
            if (
                not isinstance(sha, str)
                or not re.fullmatch("[a-f0-9]{64}", sha)
                or type(size) is not int
                or size <= 0
            ):
                raise Rejected("成片指纹或大小异常")
            check(
                "sp_edition",
                (pid, uid, vid, sha, size),
                [("work=? AND uid=?", (uid, vid)), ("work=? AND digest=? AND size=?", (uid, sha, size))],
                label,
            )
    if old and stamp != old[0]:
        conflicts.append("同批映射内容已变化，请核对差异")
    if apply:
        if conflicts:
            raise Conflict("、".join(conflicts))
        for name, values in pending:
            db.execute(f"INSERT INTO {name} VALUES({','.join('?' for _ in values)})", values)
        db.execute("INSERT OR IGNORE INTO sp_import VALUES(?,?,?)", (pid, batch, stamp))
    return dict(
        batch=batch,
        fingerprint=stamp,
        counts=counts,
        conflicts=conflicts,
        inserted=len(pending) if apply else 0,
    )
