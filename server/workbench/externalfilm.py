"""Director-selected complete movies, independent of the audio/video job queue."""
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

from . import cuthistory
from .db import connect, transaction, dumps
from .errors import Rejected, Conflict, row
from .storage import file_sha256

MAX_BYTES = 8 * 1024**3


def adopted(db, eid, expected):
    current = db.execute(
        "SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='publish'", (eid,)
    ).fetchone()
    if not current or not current[0]:
        raise Rejected("请先在第 10 步采用发布文案，再上传整片")
    if current[0] != expected:
        raise Conflict("第 10 步采用稿已变化，请刷新并核对文案后重新上传")


def _movie(store, digest):
    # Reuse the archived file store so backups retain the director's originals.
    path = store.blob_path(digest)
    if path.resolve() != path:
        raise Rejected("整片文件位置异常")
    return path


def _duration(path):
    # Force the local MP4 demuxer and exclude embedded cover art.
    raw = subprocess.check_output([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
        "-select_streams", "V:0", "-show_entries", "stream=duration,width,height:format=duration:format_tags=major_brand",
        "-of", "json", str(path),
    ], stderr=subprocess.PIPE, timeout=60)
    media = json.loads(raw)
    fmt = media.get("format") or {}
    stream = next(iter(media.get("streams") or []), {})
    duration = float(stream.get("duration") or fmt.get("duration") or 0)
    if (not stream.get("width") or not stream.get("height") or not math.isfinite(duration)
            or duration <= 0 or (fmt.get("tags") or {}).get("major_brand", "").strip() == "qt"):
        raise Rejected("请上传有可播放画面和有效片长的 MP4 整片")
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output",
        "-protocol_whitelist", "file", "-f", "mov", "-i", str(path),
        "-map", "0:V:0", "-map", "0:a:0?", "-f", "null", "-",
    ], check=True, capture_output=True, timeout=600)
    return duration


def _choose(db, eid, movie):
    db.execute(
        "INSERT INTO director_movie_choice(episode_id,movie) VALUES(?,?) "
        "ON CONFLICT(episode_id) DO UPDATE SET movie=excluded.movie WHERE movie<>excluded.movie",
        (eid, movie),
    )


def upload(wb, eid, publish, filename, stream):
    with connect(wb.db_path) as db:
        adopted(db, eid, publish)
    if not filename or Path(filename).suffix.lower() != ".mp4":
        raise Rejected("请选择 MP4 整片")
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    if not 0 < size <= MAX_BYTES:
        raise Rejected("整片不能为空或超过 8 GiB")
    stream.seek(0)
    platforms = wb.compose_publish(eid, publish)["unifiedPlatforms"]
    root = wb.store.root
    with tempfile.TemporaryDirectory(dir=root, prefix=".director-") as scratch:
        pending = Path(scratch) / "movie.mp4"
        digest = hashlib.sha256()
        with pending.open("xb") as out:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
                out.write(block)
        if pending.stat().st_size != size:
            raise Rejected("上传未完成，请重新选择整片")
        sha = digest.hexdigest()
        dest = _movie(wb.store, sha)
        try:
            duration = _duration(pending)
        except (subprocess.SubprocessError, ValueError) as exc:
            raise Rejected("整片无法完整解码，请检查 MP4 文件") from exc
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Heavy I/O stays outside the production DB write lock.
        if dest.exists() and file_sha256(dest) != sha:
            raise Conflict("已留存的整片内容发生变化，请核对原文件")
        with transaction(wb.db_path) as db:
            adopted(db, eid, publish)
            if not dest.exists():
                os.link(pending, dest)
            db.execute(
                "INSERT INTO director_movie(id,episode_id,publish,sha256,bytes,duration,created_at,platforms) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(episode_id,publish,sha256) DO NOTHING",
                (uuid4().hex, eid, publish, sha, size, duration, wb.clock(), dumps(platforms)),
            )
            saved = db.execute(
                "SELECT id FROM director_movie WHERE episode_id=? AND publish=? AND sha256=?", (eid, publish, sha)
            ).fetchone()[0]
            _choose(db, eid, saved)
    return listing(wb, eid)


def uploaded(wb, db, eid, ident):
    item = row(db, "SELECT m.*,e.display_code,e.project_id,k.topic_id FROM director_movie m "
               "JOIN episode e ON e.id=m.episode_id LEFT JOIN kickoff k ON k.episode_id=e.id "
               "WHERE m.episode_id=? AND m.id=?", eid, ident, missing="本集没有该版手动成片")
    path = _movie(wb.store, item["sha256"])
    if not cuthistory._matches(path.parent, path, item["sha256"]):
        raise Rejected("所选整片缺失或文件内容已改变，已保留原记录")
    return item, path


def chosen(wb, db, eid):
    """Read the pin independently of any later automatic render or approval."""
    result = db.execute("SELECT movie FROM director_movie_choice WHERE episode_id=?", (eid,)).fetchone()
    if not result:
        return None
    ident = result[0]
    if ":" in ident:
        did, sha = ident.split(":", 1)
        found = db.execute("SELECT versions FROM delivery WHERE episode_id=? AND id=? AND scope='full'", (eid, did)).fetchone()
        if found:
            folder = wb.store.root / "video-production" / did / "finecut"
            if any(v["id"] == sha and v["available"] and v["state"] == "已交片" for v in cuthistory.listing(folder, {})):
                return dict(id=ident, manual=False, available=True, publish=json.loads(found[0]).get("publish"))
        return dict(id=ident, manual=False, available=False)
    item = db.execute("SELECT sha256, publish FROM director_movie WHERE episode_id=? AND id=?", (eid, ident)).fetchone()
    path = _movie(wb.store, item[0]) if item else None
    return dict(id=ident, manual=True, publish=item[1] if item else None, available=bool(item and cuthistory._matches(path.parent, path, item[0])))


def listing(wb, eid):
    with connect(wb.db_path) as db:
        row(db, "SELECT id FROM episode WHERE id=?", eid)
        selected = db.execute("SELECT movie FROM director_movie_choice WHERE episode_id=?", (eid,)).fetchone()
        records = db.execute(
            "SELECT m.id, m.created_at AS at, m.duration, m.publish, m.sha256, v.display_no AS edition "
            "FROM director_movie m JOIN version v ON v.id=m.publish WHERE m.episode_id=? ORDER BY m.rowid DESC",
            (eid,),
        ).fetchall()
        deliveries = db.execute(
            "SELECT d.id, v.display_no, v.id FROM delivery d JOIN version v ON v.id=json_extract(d.versions,'$.publish') "
            "WHERE d.episode_id=? AND d.scope='full' ORDER BY d.rowid DESC", (eid,)
        ).fetchall()
    items = []
    for r in records:
        p = _movie(wb.store, r["sha256"])
        items.append(dict(r, manual=True, available=cuthistory._matches(p.parent, p, r["sha256"])))
    for did, edition, publish in deliveries:
        folder = wb.store.root / "video-production" / did / "finecut"
        for v in cuthistory.listing(folder, {}):
            if v["state"] == "已交片":
                items.append(dict(id=did+":"+v["id"], delivery=did, sha256=v["id"], at=v["at"],
                                  manual=False, available=v["available"], edition=edition, publish=publish))
    items.sort(key=lambda x: x["at"], reverse=True)
    return dict(items=items, selected=selected[0] if selected else None)


def select(wb, eid, ident):
    result = listing(wb, eid)
    if not any(x["id"] == ident and x["available"] for x in result["items"]):
        raise Rejected("请选择本集可读取的正式交片")
    with transaction(wb.db_path) as db:
        _choose(db, eid, ident)
    return dict(result, selected=ident)
