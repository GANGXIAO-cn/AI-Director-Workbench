"""Export local, version-bound, user-selected movies. No publisher network calls."""
from functools import lru_cache
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_STORED

from PIL import Image

from . import cuthistory, spworks, spcreative
from .db import connect, transaction, dumps
from .errors import Conflict, Rejected, row
from .remake import RemakeStore, probe_video
from .storage import canonical, file_sha256, sha256_bytes


def frozen_copy(root, delivery):
    try:
        folder = root / delivery["relpath"]
        meta = json.loads((folder / "manifest.json").read_bytes())
        raw = (folder / "episode.json").read_bytes()
        if (
            sha256_bytes(canonical(meta)) != delivery["manifest_hash"]
            or meta["deliveryId"] != delivery["id"]
            or meta["files"]["episode.json"] != sha256_bytes(raw)
        ):
            return {}
        info = json.loads(raw)["workbench"]
        if (
            not info["adopted"].get("publish")
            or info["adopted"]["publish"] != json.loads(delivery["versions"])["publish"]
        ):
            return {}
        pack = info["page"]["publish"]
        fields = {}
        if pack and pack.get("unifiedFourPlatform"):
            for key, _, _, value in pack["fields"]:
                platform, _, name = key.partition("-")
                if platform in ("youtube", "facebook", "instagram"):
                    fields.setdefault(platform, {})[name] = value
        return fields
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def platform_fields(copy, kind):
    if kind not in ("video", "reel"):
        raise Rejected("请选择 Facebook 视频类型")
    result = {}
    for key in ("youtube", "facebook", "instagram"):
        data = copy.get(key)
        if not data:
            if key == "facebook" and kind == "video":
                result[key] = {"kind": "video"}
            continue
        body = data.get("description", "")
        if key == "youtube":
            result[key] = dict(
                description=body,
                title=data.get("title", ""),
                tags=[v.strip() for v in data.get("tags", "").split(",") if v.strip()],
            )
        else:
            tags = list(
                dict.fromkeys(t.lstrip("#") for t in data.get("hashtags", "").split() if t.lstrip("#"))
            )
            if key == "facebook":
                result[key] = dict(description=body, tags=tags, kind=kind)
                if kind == "video":
                    result[key]["title"] = data.get("title", "")
            else:
                result[key] = dict(caption=body, tags=tags[:5])
    return result


def source(wb, mode, key, selected, *, bind_project=""):
    root = wb.store.root
    warnings = []
    saved = topic = None
    creative = None
    if mode == "episode":
        with connect(wb.db_path) as db:
            d = row(
                db,
                """SELECT d.*, e.project_id, e.display_code, k.topic_id FROM delivery d
                JOIN episode e ON d.episode_id=e.id LEFT JOIN kickoff k ON e.id=k.episode_id
                WHERE d.id=? AND d.scope='full'""",
                key,
                missing="没有本次正式交付记录",
            )
            versions = json.loads(d["versions"])
            creative = spcreative.for_publish(db, d["project_id"], versions.get("publish"), versions)
        pid, topic = d["project_id"], d["topic_id"]
        name, origin = d["display_code"], "episode:" + d["episode_id"]
        folder = root / "video-production" / key / "finecut"
        item = next((v for v in cuthistory.listing(folder, {}) if v["id"] == selected), None)
        if not item or item["state"] != "已交片" or not item["available"]:
            raise Rejected("仅可导出本机可读的已交片版本")
        movie = cuthistory.playback(folder, selected)
        when = item["at"]
        copy = frozen_copy(root, d)
        label = "本次交付的第 10 步文案"
    elif mode == "director":
        from .externalfilm import uploaded
        with connect(wb.db_path) as db:
            record, movie = uploaded(wb, db, key, selected)
            creative = spcreative.for_publish(db, record["project_id"], record["publish"])
        pid, topic = record["project_id"], record["topic_id"]
        name, origin = record["display_code"], "episode:" + key
        selected, when = record["sha256"], record["created_at"]
        copy = json.loads(record["platforms"])
        label = "导演手动上传时绑定的第 10 步文案"
    elif mode == "remake":
        store = RemakeStore(root, wb)
        state = store.load(key)
        pid, name = state["projectId"], state["title"]
        saved, origin = state.get("publishingWork"), "remake:" + key
        cut = state["finecut"]
        when = cut.get("renderedAt")
        movie = store._dir(key) / "finecut" / (key + "_成片.mp4")
        if not when or str(movie) != cut.get("outputVideo") or movie.resolve() != movie:
            raise Rejected("上次渲染文件无法确认")
        if selected and str(selected) != str(when):
            raise Conflict("成片已更新，请重新选择")
        selected = cut.get("renderSha256")
        if selected and cut.get("creativeRender") == selected:
            creative = spcreative.clean(cut.get("creative"))
        clips = [
            (state["videos"].get(s["id"]) or {}).get("videoPath") or s.get("clipPath")
            for s in state["segments"]
        ]
        if cut.get("renderClips") != clips:
            warnings.append("当前选段已变化，导出的是上次渲染成片")
        copy = {}
        if selected and state.get("publishCopyRender") == when and not state.get("publishCopyError"):
            copy = (state.get("publishCopy") or {}).get("platforms") or {}
        label = "本次拉片渲染文案"
    else:
        raise Rejected("未知成片来源")
    with connect(wb.db_path) as db:
        if bind_project and bind_project != pid:
            raise Conflict("所选项目与成片不符，请重新打开导出窗口")
        if not bind_project and not spworks.bound(db, pid):
            raise Rejected("请重新打开导出窗口确认绑定项目")
    if (
        not movie
        or not movie.is_file()
        or movie.resolve() != movie
        or not 0 < movie.stat().st_size <= 8 * 1024**3
    ):
        raise Rejected("成片不可读或超过 8 GiB")
    sha = file_sha256(movie)
    if selected and sha != selected:
        raise Conflict("成片已改变，请重新选择")
    info = probe_video(movie)
    if not info["hasVideo"] or info["duration"] <= 0:
        raise Rejected("所选版本没有有效视频")
    if info["width"] > info["height"] and copy.get("youtube"):
        # A pre-edit script cannot prove the chapter offsets of a particular cut.
        desc = copy["youtube"].get("description", "")
        copy["youtube"]["description"] = "\n".join(
            line
            for line in desc.split("\n")
            if not re.match(
                r"^\s*(?:chapters?[:：]?\s*$|章节[:：]?\s*$|[-•*\[]?\s*(?:\d{1,2}:)?\d{1,3}:\d{2}(?!\d))",
                line,
                re.I,
            )
        ).strip()
        warnings.append("横屏章节时间尚未核实，已留待在发布页按本版成片补充")
    absent = [k for k in ("youtube", "facebook", "instagram") if not copy.get(k)]
    if absent:
        warnings.append("文案待补：" + "、".join(absent))
    return dict(
        project=pid,
        name=name,
        source=origin,
        topic=topic,
        saved=saved,
        path=movie,
        sha=sha,
        size=movie.stat().st_size,
        at=when,
        seconds=info["duration"],
        label=label if copy else "没有确认对应的文案",
        creative=creative,
        copy=copy,
        warnings=warnings,
    )


def cover_file(raw):
    if not raw:
        return {}
    if len(raw) > 20 * 1024**2:
        raise Rejected("封面超过 20 MiB，请更换或取消封面")
    try:
        with Image.open(BytesIO(raw)) as im:
            ext = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}[im.format]
            if im.width * im.height > 40_000_000:
                raise Rejected("封面超过 4000 万像素，请更换或取消封面")
            if getattr(im, "n_frames", 1) != 1:
                raise Rejected("封面必须是静态单帧图片，请更换或取消封面")
            im.verify()
        with Image.open(BytesIO(raw)) as im:
            im.load()
    except Image.DecompressionBombError as exc:
        raise Rejected("封面超过 4000 万像素，请更换或取消封面") from exc
    except (KeyError, OSError, ValueError, SyntaxError, EOFError) as exc:
        raise Rejected("封面格式不支持或图片损坏，请换用完整的 JPEG、PNG、WebP 或取消封面") from exc
    return {"common": f"cover-{sha256_bytes(raw)}.{ext}"}


def export(wb, mode, key, selected, *, cover=b"", kind="reel", bind_project=""):
    args = dict(cover=cover, kind=kind, bind_project=bind_project)
    if mode != "remake":
        return _export(wb,mode,key,selected,**args)
    from .finecutmedia import exclusive
    folder = RemakeStore(wb.store.root,wb)._dir(key)/"finecut"
    if not folder.is_dir() or folder.resolve() != folder:
        raise Rejected("拉片成片目录不可用")
    with exclusive(folder) as acquired:
        if not acquired:
            raise Conflict("本集正在精剪或核对历史关联，请稍后重试")
        return _export(wb,mode,key,selected,**args)


def _export(wb,mode,key,selected,*,cover,kind,bind_project):
    covers = cover_file(cover)
    src = source(wb, mode, key, selected, bind_project=bind_project)
    pid, movie = src["project"], src["path"]
    video = dict(path="movie.mp4", bytes=src["size"], sha256=src["sha"])
    platforms = platform_fields(src["copy"], kind)
    with transaction(wb.db_path) as db:
        if bind_project:
            spworks.bind(db, pid)
        work = spworks.identity(db, pid, src["source"], src["topic"], saved=src["saved"], historical=True)
        version = spworks.edition(db, pid, work, src["sha"], src["size"])
        m = dict(
            schema_version="1.0",
            project_id=spworks.PROJECT,
            work_uid=work,
            version_uid=version,
            video=video,
            series="PUGGY ROOM",
            purpose="regular",
            ai_generated=True,
            covers=covers,
            platforms=platforms,
        )
        creative = src.get("creative")
        fp = spworks.digest(dict(manifest=m, creative=creative) if creative else m)
        prior = db.execute(
            "SELECT uid FROM sp_package WHERE project_id=? AND fingerprint=?", (pid, fp)
        ).fetchone()
        m["delivery_uid"] = prior[0] if prior else uuid4().hex
        attachment = None
        if creative:
            attachment = dict(schema_version="1.0", project_id=m["project_id"], work_uid=work,
                              version_uid=version, delivery_uid=m["delivery_uid"], video_sha256=src["sha"],
                              series=m["series"], purpose=m["purpose"], creative=creative)
        if not prior:
            db.execute("INSERT INTO sp_package VALUES(?,?,?,?)", (pid, m["delivery_uid"], fp, dumps(m)))
            spcreative.put(db, pid, "zip:" + m["delivery_uid"], attachment)
    dest = archive_path(wb, m["delivery_uid"])
    dest.parent.mkdir(exist_ok=True)
    if not dest.exists():
        # Build beside the cache and atomically publish without replacing an earlier export.
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".export-") as scratch:
            pending = Path(scratch) / "package.zip"
            with ZipFile(pending, "x", compression=ZIP_STORED, allowZip64=True) as archive:
                archive.writestr("manifest.json", manifest_bytes(m))
                if attachment:
                    archive.writestr("creative.json", manifest_bytes(attachment))
                if cover:
                    archive.writestr(covers["common"], cover)
                entry = ZipInfo.from_file(movie, video["path"], strict_timestamps=False)
                digest = hashlib.sha256()
                with movie.open("rb") as original, archive.open(entry, "w") as output:
                    for chunk in iter(lambda: original.read(1024 * 1024), b""):
                        digest.update(chunk)
                        output.write(chunk)
                if digest.hexdigest() != src["sha"] or entry.file_size != src["size"]:
                    raise Conflict("导出期间成片发生变化，请重新选择")
            try:
                os.link(pending, dest)
            except FileExistsError:
                pass
    verify_archive(dest, m, attachment)
    return dict(
        filename=download_name(src["name"], m["delivery_uid"]),
        manifest=m,
        **{k: src[k] for k in ("name", "at", "seconds", "label", "warnings")},
    )


def download_name(name, uid):
    title = re.sub(r"[^\w .-]+", "_", name or "").strip(" ._")[:48] or "成片"
    return f"PUGGY ROOM-{title}-发布包-{uid[:8]}.zip"


def archive_path(wb, uid):
    if not re.fullmatch("[a-f0-9]{32}", uid):
        raise Rejected("发布包编号无效")
    path = wb.store.root / "发布包" / (uid + ".zip")
    if path.resolve() != path or path.is_symlink():
        raise Rejected("发布包位置异常")
    return path


def manifest_bytes(manifest):
    return json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode()


def verify_archive(path, manifest, attachment=None):
    if not path.is_file() or path.resolve() != path:
        raise Rejected("未找到 ZIP 发布包，请重新导出")
    st = path.stat()
    try:
        _check_zip(path, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns), dumps(manifest),
                   dumps(attachment) if attachment else None)
    except (BadZipFile, ValueError, RuntimeError, EOFError) as exc:
        raise Conflict("原 ZIP 发布包内容发生变化，已保留原文件，请核对") from exc


@lru_cache(maxsize=32)
def _check_zip(path, file_identity, serialized, attachment=None):
    """Reuse verification across the download and range requests until file metadata changes."""
    manifest = json.loads(serialized)
    raw = manifest_bytes(manifest)
    video = manifest["video"]
    expected = {"manifest.json": sha256_bytes(raw), "movie.mp4": video["sha256"]}
    if attachment:
        expected["creative.json"] = sha256_bytes(manifest_bytes(json.loads(attachment)))
    if cover := manifest["covers"].get("common"):
        expected[cover] = cover.removeprefix("cover-").split(".")[0]
    with ZipFile(path) as archive:
        if sorted(archive.namelist()) != sorted(expected):
            raise ValueError("unexpected entries")
        for info in archive.infolist():
            if info.compress_type != ZIP_STORED:
                raise ValueError("unexpected compression")
            digest = hashlib.sha256()
            with archive.open(info) as item:
                for chunk in iter(lambda: item.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != expected[info.filename]:
                raise ValueError("content changed")


def text_delivery(wb, did, output):
    """Archive the verified local handoff verbatim without running an H3 exporter."""
    with connect(wb.db_path) as db:
        delivery = row(db, "SELECT d.*, e.display_code FROM delivery d JOIN episode e ON e.id=d.episode_id "
                       "WHERE d.id=?", did)
    if (delivery["scope"] != "full" or delivery["state"] != "deliverable"
            or not json.loads(delivery["versions"]).get("publish")):
        raise Rejected("仅可下载已通过核验的正式图文包")
    root = wb.store.root / delivery["relpath"]
    if root.resolve() != root or not root.is_relative_to(wb.store.root):
        raise Rejected("图文交付位置异常")
    status = wb.verify_delivery(did)
    if not status["ok"]:
        raise Rejected("本次交付文件未通过核验，请在第 11 步查看缺项", detail=status["errors"])
    raw = (root / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    if sha256_bytes(canonical(manifest)) != delivery["manifest_hash"] or manifest["deliveryId"] != did:
        raise Conflict("交付清单已变化，请重新核验")
    with ZipFile(output, "w", compression=ZIP_STORED, allowZip64=True) as archive:
        archive.writestr("manifest.json", raw)
        for rel, expected in manifest["files"].items():
            path = root / rel
            if (not path.is_relative_to(root) or path.resolve() != path or Path(rel).is_absolute()
                    or "\\" in rel or ".." in Path(rel).parts or rel == "manifest.json"):
                raise Rejected("图文交付中存在无效路径")
            entry = ZipInfo.from_file(path, rel, strict_timestamps=False)
            digest = hashlib.sha256()
            with path.open("rb") as original, archive.open(entry, "w") as dest:
                for data in iter(lambda: original.read(1024 * 1024), b""):
                    digest.update(data)
                    dest.write(data)
            if digest.hexdigest() != expected:
                raise Conflict("图文交付文件已变化，请重新核验")
    output.seek(0)
    return re.sub(r"[^\w .-]+", "_", delivery["display_code"]) + "-图文包-" + did[:8] + ".zip"
