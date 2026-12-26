"""Director-facing video controls on the existing authenticated local API."""
from fastapi import APIRouter, Body, File, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from typing import Literal

from .errors import Rejected, NotFound
from .videoqueue import safe_id
from . import videoplan, videochannels


class Binding(BaseModel):
    source: str
    slot: int = Field(ge=1, le=50)
    seconds: float | None = Field(default=None, ge=0)
    note: str


class Segment(BaseModel):
    segment: str
    automatic: bool = False
    dependencies: list[Binding] = Field(default_factory=list)


class Workflow(BaseModel):
    workflow: str


class Account(BaseModel):
    name: str
    site: str
    instance: str = "plus"
    capacity: int = Field(ge=1)
    key: str = ""
    pool: str = ""
    pool_capacity: int | None = None


def router(queue, external, wb=None, worker=None):
    api = APIRouter(prefix="/api/video")

    def call(fn, *args, **kwargs):
        if external:
            raise Rejected("请从主工作台打开视频生成")
        try:
            return fn(*args, **kwargs)
        except (ValueError, KeyError, FileNotFoundError) as exc:
            raise Rejected(str(exc)) from exc

    @api.get("/skills/finecut.zip")
    def finecut_skill():
        from .skillarchive import archive
        path = call(archive, queue.data.parent/"output"/"技能包")
        return FileResponse(path, media_type="application/zip", filename=path.name)

    @api.get("/music-channel")
    def music_default():
        return {"channel": call(wb.get_setting, "music-channel", "suno") if wb else "suno"}

    @api.put("/music-channel/{channel}")
    def save_music_default(channel: Literal["suno", "sound"]):
        if not wb:
            raise Rejected("请从主工作台设置配乐")
        call(wb.put_setting, "music-channel", channel)
        return {"channel": channel}

    @api.get("/channels")
    def channels():
        return call(videochannels.catalog, queue)

    @api.put("/channels")
    def save_channel(body: dict):
        return call(videochannels.save, queue, body)

    @api.put("/channels/{cid}/default")
    def default_channel(cid: str):
        return call(videochannels.set_default, queue, cid)

    @api.get("/workflows")
    def workflows():
        return call(queue.workflows)

    @api.put("/workflows/{kind}")
    def save_workflow(kind: Literal["h3", "suno"], body: Workflow):
        return call(queue.set_workflow, kind, body.workflow)

    @api.get("/accounts")
    def accounts():
        return call(queue.accounts)

    @api.put("/accounts")
    def save_account(body: Account):
        call(queue.account, **body.model_dump())
        return {"ok": True, "savedKeyToConfig": bool(body.key)}

    @api.put("/accounts/{name}/default")
    def set_default_account(name: str):
        return call(queue.set_default_account, name)

    @api.get("/{delivery}")
    def status(delivery: str, conversation: Literal["package", "finecut"] | None = None):
        from .db import connect
        folder = queue.root / call(safe_id, delivery)
        view=call(queue.view, delivery)
        if view.get("music") and view["music"].get("handoff"):
            from .cuthistory import listing
            history = call(listing, folder / "finecut", view["cut"])
            if history:
                view["cut"]["history"] = history
        failures, retry_at = 0, None
        if wb and not view["music"]:
            with connect(wb.db_path) as db:
                row=db.execute("SELECT f.state,f.error,r.attempts,r.retry_at FROM film_start f JOIN delivery d ON d.episode_id=f.episode_id "
                               "LEFT JOIN film_start_recovery r ON r.episode_id=f.episode_id AND r.publish=f.publish AND r.delivery=d.id "
                               "WHERE d.id=? AND d.scope='full' AND d.state='deliverable' "
                               "AND json_extract(d.versions,'$.publish')=f.publish AND (f.delivery=d.id OR (f.delivery IS NULL "
                               "AND d.id=(SELECT id FROM delivery WHERE episode_id=f.episode_id AND scope='full' AND state='deliverable' "
                               "AND json_extract(versions,'$.publish')=f.publish ORDER BY rowid DESC LIMIT 1)))",(delivery,)).fetchone()
            view["start"]=dict(state=row["state"], error=row["error"]) if row else None
            if row and row["state"] in ("待开工", "等待自动重试", "开工受阻"):
                failures, retry_at = row["attempts"] or 0, row["retry_at"]
        if not view.get("ended"):
            progress = videoplan.planning_progress(folder, failures, retry_at)
            if progress:
                view["planning"] = progress
        if conversation:
            from .filmconversation import messages
            view["messages"] = call(messages, queue, call(safe_id, delivery), conversation, view)
        return view

    @api.get("/{delivery}/references")
    def refs(delivery: str):
        slots, _ = call(videoplan.material, queue.data, delivery)
        return slots

    def require_generation(delivery):
        from .filmauto import delivery_skips_video
        if call(delivery_skips_video, queue.data / "workbench.sqlite", delivery):
            raise Rejected("本集选择不生成视频，请在图文交付中下载素材或上传成片")

    @api.post("/{delivery}/plan")
    def suggest(delivery: str):
        require_generation(delivery)
        return call(
            videoplan.plan, queue.data, delivery, queue.root / call(safe_id, delivery)
        )

    @api.post("/{delivery}/queue")
    def submit(delivery: str, body: list[Segment]):
        require_generation(delivery)
        call(queue.enqueue_batch, delivery, [s.model_dump() for s in body])
        return call(queue.view, delivery)

    @api.post("/{delivery}/production")
    def production(delivery: str, body: list[Segment]):
        require_generation(delivery)
        call(
            queue.enqueue_batch,
            delivery,
            [s.model_dump() for s in body],
            whole_episode=True,
        )
        return call(queue.view, delivery)

    @api.get("/{delivery}/bgm")
    def bgm(delivery: str):
        info = call(queue.view, delivery)["music"]
        if not info or not info["audio"]:
            raise NotFound("本集配乐尚未返回")
        return FileResponse(queue.data / info["audio"])

    @api.post("/{delivery}/bgm/retry")
    def retry_music(delivery: str):
        require_generation(delivery)
        call(safe_id, delivery)
        if queue.is_ended(delivery):
            raise Rejected("本集制作已结束，无法恢复配乐任务")
        with queue.db() as db:
            row = db.execute(
                "SELECT * FROM soundtrack WHERE delivery=?", (delivery,)
            ).fetchone()
            if row and row["state"] == "精剪交接待恢复":
                db.execute("UPDATE media_retry SET until=0 WHERE delivery=? AND segment='' AND round=0", (delivery,))
                db.execute(
                    "UPDATE soundtrack SET state='已就绪',error='' WHERE delivery=?",
                    (delivery,),
                )
                queue.wake.set()
                return {"restored": True}
            if not row or row["state"] not in ("待核对", "需处理", "云端失败"):
                raise Rejected("当前没有需要恢复的配乐任务")
            if row["attempted"] and not row["task"]:
                raise Rejected("上次提交结果未明，请先核对云端原任务")
            if row["state"] == "云端失败":
                import secrets
                from .productionmusic import _archive_failed_music
                _archive_failed_music(queue, delivery, row["task"], row["error"] or "云端确认本次配乐生成失败")
                db.execute(
                    "UPDATE soundtrack SET state='排队中',account=NULL,task=NULL,attempted=0,"
                    "brief=json_set(brief,'$.seed',?),error='' WHERE delivery=?",
                    (secrets.randbelow(2**31), delivery),
                )
            else:
                db.execute(
                    "UPDATE soundtrack SET state=CASE WHEN task IS NULL THEN '排队中' ELSE '生成中' END,error='' WHERE delivery=?",
                    (delivery,),
                )
        queue.wake.set()
        return call(queue.view, delivery)

    @api.post("/{delivery}/continue")
    def continue_episode(delivery: str):
        from .filmauto import resume_delivery
        return call(resume_delivery, wb, delivery)

    @api.get("/{delivery}/history/{digest}")
    def history_movie(delivery: str, digest: str):
        from .cuthistory import playback
        movie = call(playback, queue.root / call(safe_id, delivery) / "finecut", digest)
        if movie is None:
            raise NotFound("此版精剪文件已不在本机")
        return FileResponse(movie, media_type="video/mp4")

    @api.get("/{delivery}/final")
    def movie(delivery: str):
        view=call(queue.view, call(safe_id, delivery))
        if not view["cut"].get("published"):
            raise NotFound("尚无可播放的成片")
        return FileResponse((queue.data/view["music"]["handoff"]).with_name("final.mp4"),media_type="video/mp4")

    @api.get("/{delivery}/finecut")
    def finecut(delivery: str):
        import json

        info = call(queue.view, delivery)["music"]
        if not info or not info["handoff"]:
            raise NotFound("精剪正在等待采用视频与配乐")
        return json.loads((queue.data / info["handoff"]).read_bytes())

    @api.post("/{delivery}/finecut/undo")
    def undo_finecut(delivery: str):
        require_generation(delivery)
        from . import filmedit
        return call(filmedit.undo_last_edit, wb, queue, call(safe_id, delivery))

    @api.post("/{delivery}/finecut/retry")
    def retry_finecut(delivery: str):
        require_generation(delivery)
        from . import filmedit
        did = call(safe_id, delivery)
        if call(queue.is_ended, did):
            raise Rejected("本集制作已结束，无法恢复精剪")
        call(filmedit.authorize_recovery, queue.root / did / "finecut")
        queue.wake.set()
        return status(did)

    @api.post("/{delivery}/finecut/remix")
    def remix_finecut(delivery: str):
        require_generation(delivery)
        from .audioremix import remix_existing_music
        call(remix_existing_music, queue, call(safe_id, delivery))
        return status(delivery)

    @api.post("/{delivery}/start/retry")
    def retry_start(delivery: str):
        require_generation(delivery)
        from . import filmauto
        did = call(safe_id, delivery)
        if wb is None:
            raise Rejected("当前未连接工作台，无法恢复开工承接")
        if call(queue.is_ended, did):
            raise Rejected("本集制作已结束，无法恢复开工承接")
        call(filmauto.resume_delivery, wb, did, authorize_unknown=True, manual_retry=True)
        return status(did)

    @api.post("/{delivery}/pause/{value}")
    def pause(delivery: str, value: bool, expected_hold: str | None = None, release_text: str | None = Body(default=None,embed=True)):
        did = call(safe_id, delivery)
        if not value:
            require_generation(delivery)
        if expected_hold and not value and wb and worker:
            from .db import transaction
            with transaction(wb.db_path) as db:
                owner=db.execute("SELECT c.id FROM continuous_run c JOIN delivery d ON d.episode_id=c.episode_id "
                                 "WHERE d.id=? AND c.state='paused' AND json_extract(c.cursor,'$.expertRuleHold')=?",
                                 (did,expected_hold)).fetchone()
                if owner:
                    wb._claim_resume(db,owner[0],expected_hold=expected_hold,release_text=release_text)
            if owner:
                worker.run_continuous(wb._advance_continuous,owner[0])
                return status(did)
        call(queue.pause, did, value, expected_hold, release_text)
        if not value and wb is not None:
            from . import filmauto, mediarequests
            if mediarequests.pending_media(queue.root / did / "planning"):
                call(filmauto.resume_delivery, wb, did, authorize_unknown=True)
        return status(did)

    @api.post("/{delivery}/end")
    def end_production(delivery: str):
        did = call(safe_id, delivery)
        call(queue.end, did)
        if wb:
            from .db import transaction
            with transaction(wb.db_path) as db:
                row = db.execute("SELECT episode_id FROM delivery WHERE id=?", (did,)).fetchone()
                if row:
                    eid = row["episode_id"]
                    db.execute(
                        "UPDATE continuous_run SET state='cancelled',pause_requested=1,"
                        "reason='已结束制作，已有稿件与素材保留',updated_at=? "
                        "WHERE episode_id=? AND state IN ('running','paused','waiting_external')",
                        (wb.clock(), eid),
                    )
                    db.execute(
                        "UPDATE film_start SET state='已结束',error='' WHERE episode_id=? AND (delivery=? OR delivery IS NULL)",
                        (eid, did),
                    )
        return status(did)

    @api.post("/{delivery}/{segment}/retry")
    def retry(delivery: str, segment: str, resubmit: bool = False, expected: str | None = None):
        require_generation(delivery)
        call(queue.retry, delivery, segment, resubmit=resubmit, expected=expected)
        return call(queue.view, delivery)

    @api.post("/{delivery}/{segment}/expert-retry")
    def retry_expert(delivery: str, segment: str):
        require_generation(delivery)
        call(queue.retry, delivery, segment, resubmit_expert=True)
        return call(queue.view, delivery)

    @api.post("/{delivery}/{segment}/adopt/{round_no}")
    def adopt(delivery: str, segment: str, round_no: int):
        require_generation(delivery)
        call(queue.adopt_round, delivery, segment, round_no)
        return call(queue.view, delivery)

    @api.post('/{delivery}/{segment}/import')
    def import_video(delivery: str, segment: str, file: UploadFile = File(...)):
        require_generation(delivery)
        from .videoimports import import_clip
        call(import_clip, queue, delivery, segment, file.file, file.filename)
        return status(delivery)

    @api.post('/{delivery}/{segment}/keep-join')
    def keep_import_join(delivery: str, segment: str):
        require_generation(delivery)
        from .videoimports import keep_join
        call(keep_join, queue, delivery, segment)
        return status(delivery)

    @api.get("/{delivery}/{segment}/reference/{slot}")
    def frame(delivery: str, segment: str, slot: int):
        return FileResponse(
            call(queue.reference_frame, delivery, segment, slot), media_type="image/png"
        )

    @api.get("/{delivery}/{segment}/video/{version}")
    def video(delivery: str, segment: str, version: str):
        folder = call(queue.media_folder, delivery, segment, version)
        if not (folder / "result.mp4").is_file():
            raise NotFound("视频尚未返回")
        return FileResponse(folder / "result.mp4", media_type="video/mp4")

    return api
