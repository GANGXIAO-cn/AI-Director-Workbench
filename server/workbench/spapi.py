"""Local-only workbench routes. Publication itself remains in the publisher UI."""
import json
import re
import subprocess
import tempfile
from urllib.parse import quote
from starlette.background import BackgroundTask

from fastapi import APIRouter, Body, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from . import spfeedback, spworks, spexport, externalfilm
from .db import connect, transaction
from .errors import Rejected, Conflict, row


def router(wb, external=False):
    api = APIRouter(prefix="/api/social")
    tasks = spfeedback.Tasks(wb)

    def require(pid):
        with connect(wb.db_path) as db:
            if not spworks.bound(db, pid):
                raise Rejected("当前项目未绑定发布系统")

    @api.get("/projects/{pid}")
    def status(pid: str):
        return tasks.view(pid)

    @api.post("/projects/{pid}/bind")
    def bind(pid: str):
        with transaction(wb.db_path) as db:
            spworks.bind(db, pid)
        return tasks.view(pid)

    @api.post("/projects/{pid}/authorize")
    def authorize(pid: str, data: dict = Body(...)):
        require(pid)
        if external:
            raise Rejected("请在主工作台配置项目授权")
        spfeedback.save_token(wb, pid, str(data.get("token", "")).strip())
        return {"saved": True}

    @api.post("/projects/{pid}/sync")
    def sync(pid: str):
        require(pid)
        if external:
            raise Rejected("请在主工作台同步运营反馈")
        return tasks.start(pid)

    @api.post("/projects/{pid}/later")
    def later(pid: str):
        require(pid)
        wb.put_setting("sp-v2-later:" + pid, spfeedback.today())
        return {"saved": True}

    @api.post("/projects/{pid}/history")
    def history(pid: str, payload: dict = Body(...)):
        require(pid)
        if external:
            raise Rejected("请在主工作台核对历史作品")
        if "remakeCsv" in payload:
            from .spremakes import associate
            return associate(wb,pid,payload["remakeCsv"],payload.get("applyFingerprint"))
        data = payload.get("mapping")
        if not isinstance(data, dict):
            raise Rejected("请选择作品号映射 JSON")
        stamp = payload.get("applyFingerprint")
        if stamp is not None and stamp != spworks.digest(data):
            raise Conflict("文件已变化，请重新预览")
        try:
            with (transaction if stamp else connect)(wb.db_path) as db:
                return spworks.mapping(db, pid, data, apply=bool(stamp))
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            raise Rejected("历史映射缺项或格式错误") from None

    # The generic browser fallback otherwise returns index.html with HTTP 200.
    @api.get("/projects/{pid}/metrics", include_in_schema=False)
    def retired_metrics(pid: str):
        raise HTTPException(status_code=404, detail="原始运营明细仅在发布系统提供")

    @api.get("/films/{eid}")
    def films(eid: str):
        return externalfilm.listing(wb, eid)

    @api.post("/films/{eid}")
    def upload_film(eid: str, publish: str = Form(...), file: UploadFile = File(...)):
        try:
            return externalfilm.upload(wb, eid, publish, file.filename, file.file)
        except OSError as exc:
            raise Rejected("整片保存失败，请检查文件、解码工具和可用空间") from exc

    @api.post("/films/{eid}/select")
    def choose_film(eid: str, data: dict = Body(...)):
        return externalfilm.select(wb, eid, data.get("id"))

    @api.get("/films/{eid}/{ident}")
    def play_film(eid: str, ident: str):
        with connect(wb.db_path) as db:
            _, path = externalfilm.uploaded(wb, db, eid, ident)
        return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, no-store"})

    @api.get("/text-delivery/{did}")
    def text_delivery(did: str):
        stream = tempfile.SpooledTemporaryFile(max_size=4 * 1024**2, mode="w+b")
        try:
            name = spexport.text_delivery(wb, did, stream)
            return StreamingResponse(iter(lambda: stream.read(1024 * 1024), b""), media_type="application/zip",
                                     background=BackgroundTask(stream.close),
                                     headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name),
                                              "Cache-Control": "private, no-store"})
        except Exception:
            stream.close()
            raise

    @api.get("/enabled/{mode}/{key}")
    def enabled(mode: str, key: str):
        with connect(wb.db_path) as db:
            if mode == "episode":
                found = db.execute(
                    "SELECT e.project_id FROM delivery d JOIN episode e ON d.episode_id=e.id " "WHERE d.id=?",
                    (key,),
                ).fetchone()
                key = found[0] if found else ""
            elif mode == "director":
                found = db.execute("SELECT project_id FROM episode WHERE id=?", (key,)).fetchone()
                key = found[0] if found else ""
            project = db.execute("SELECT config_id,name FROM project WHERE id=?", (key,)).fetchone()
            if mode not in ("episode", "remake", "director") or not project or project["config_id"] != "puggy":
                return {"enabled": False}
            return dict(enabled=True, bound=spworks.bound(db, key), projectId=key, name=project["name"])

    @api.post("/export")
    def export(
        mode: str = Form(...),
        key: str = Form(...),
        selected: str = Form(""),
        kind: str = Form("reel"),
        bindProject: str = Form(""),
        cover: UploadFile | None = File(None),
    ):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise Rejected("未知成片编号")
        try:
            raw = cover.file.read(20 * 1024 * 1024 + 1) if cover else b""
            if cover and not 0 < len(raw) <= 20 * 1024 * 1024:
                raise Rejected("封面不能为空或超过 20 MiB，请更换或取消封面")
            return spexport.export(wb, mode, key, selected, cover=raw, kind=kind, bind_project=bindProject)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise Rejected("成片读取或导出失败，请检查所选版本和磁盘空间") from exc

    @api.get("/download/{uid}")
    def download(uid: str, name: str = ""):
        path = spexport.archive_path(wb, uid)
        with connect(wb.db_path) as db:
            record = row(db, "SELECT project_id,manifest FROM sp_package WHERE uid=?", uid, missing="未找到该发布包")
            from . import spcreative
            attachment = spcreative.get(db, record["project_id"], "zip:" + uid)
        spexport.verify_archive(path, json.loads(record["manifest"]), attachment)
        return FileResponse(
            path,
            media_type="application/zip",
            filename=spexport.download_name(name, uid),
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    return api
