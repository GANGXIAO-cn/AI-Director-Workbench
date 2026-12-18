"""Durable per-card receipts for native image jobs in the five-step workflow."""
import fcntl
import json
import time
import uuid
from pathlib import Path

from .db import connect, dumps, transaction
from .errors import Rejected
from .images import image_wait_timeout
from .storage import write_atomic


def dispatch(store, state, target, channel, request=None):
    session, card = state["id"], target["id"]
    folder = store._dir(session) / "assets"
    folder.mkdir(exist_ok=True)
    db_path = store.wb.db_path
    with (folder / (card + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Rejected("该素材卡已有请求正在执行")
        with transaction(db_path) as db:
            row = db.execute("SELECT * FROM remake_image_job WHERE session=? AND card=? AND state='active'",
                             (session, card)).fetchone()
            if row:
                job, spec, attempts, due = row["id"], json.loads(row["spec"]), json.loads(row["attempts"]), row["due"]
                channel = row["channel"]
            elif request is None:
                return
            else:
                job = uuid.uuid4().hex
                attempts, due = [], 0
                spec = dict(request, timeout=image_wait_timeout(db, channel, "generate"),
                            previousUrl=target.get("boundImageUrl"), previousMode=target.get("actionMode"))
                db.execute("INSERT INTO remake_image_job VALUES(?,?,?,?,?,'active','[]',?,NULL)",
                           (job, session, card, channel, dumps(spec), time.time()))
        provider = store.wb.image_providers_map.get(channel)
        if not provider:
            raise Rejected("原生图连接不可用")

        def finish(status, message=None):
            with transaction(db_path) as db:
                db.execute("UPDATE remake_image_job SET state=?,error=? WHERE id=?", (status,message,job))

        def current():
            latest = store.load(session)
            item = next((a for a in latest["assets"] if a["id"] == card), {})
            return latest, item

        latest, item = current()
        if latest.get("paused"):
            raise Rejected("制作已暂停")
        if item.get("imageJob") == job:
            finish("done")
            return
        if (item.get("boundImageUrl"),item.get("actionMode")) != (spec["previousUrl"],spec["previousMode"]):
            finish("superseded")
            return
        outcome = provider.inspect(attempts[-1]) if attempts else None
        if len(attempts) > 1 and (not outcome or outcome.state != "succeeded"):
            for previous in reversed(attempts[:-1]):
                saved = provider.inspect(previous)
                if saved and saved.state == "succeeded":
                    outcome = saved
                    break
        if not outcome or outcome.state == "unknown":
            if attempts and time.time() < due:
                raise Rejected("原请求结果待核对，后台将复查")
            if attempts:
                confirmed = getattr(provider, "cannot_retrieve", None)
                if not confirmed or not all(confirmed(rid) for rid in attempts):
                    message = "原请求尚未确认结束且无图，仅复查原请求，不补发"
                    with transaction(db_path) as db:
                        db.execute("UPDATE remake_image_job SET due=?,error=? WHERE id=?", (time.time()+30,message,job))
                    raise Rejected(message)
            if len(attempts) >= 3:
                finish("unresolved", "两次补发后结果仍未知")
                raise Rejected("原批次两次补发后仍未收到图片")
            # Reservation and binding persist before leaving the process.
            attempts.append("rmk_" + uuid.uuid4().hex)
            with transaction(db_path) as db:
                db.execute("UPDATE remake_image_job SET attempts=?,due=? WHERE id=?",
                           (dumps(attempts),time.time()+spec["timeout"]+30,job))
            payload = dict(spec, local_request_id=attempts[-1])
            if len(attempts) > 1 and hasattr(provider, "in_flight"):
                payload["before_send"] = lambda: (not current()[0].get("paused")
                                                   and all(confirmed(rid) for rid in attempts[:-1]))
            outcome = provider.submit(payload)
            if outcome.state == "deferred":
                with transaction(db_path) as db:
                    db.execute("UPDATE remake_image_job SET attempts=?,due=?,error=? WHERE id=?",
                               (dumps(attempts[:-1]), time.time()+30, outcome.error, job))
                raise Rejected(outcome.error)
            if outcome.state == "unknown":
                with transaction(db_path) as db:
                    db.execute("UPDATE remake_image_job SET due=?,error=? WHERE id=?", (time.time()+30,outcome.error,job))
                raise Rejected("原请求结果未知，30 秒后在本批次复查")
        if outcome.state != "succeeded" or not outcome.data:
            finish("failed", outcome.error)
            raise Rejected(outcome.error or "生图失败")
        with store._get_state_lock():
            latest, item = current()
            if (item.get("boundImageUrl"),item.get("actionMode")) != (spec["previousUrl"],spec["previousMode"]):
                finish("superseded")
                return
            from .remake_compare import generated_asset, remember_image
            path, url = generated_asset(store,session,outcome.data)
            remember_image(item,url)
            item.update(actionMode="generate", imageJob=job, boundImagePath=str(path), captionPending=True,
                        boundImageUrl=url,
                        boundAssetNote="已生成单图")
            store.save(latest)
        finish("done")
        store.caption_asset(session, card)


def recover(store):
    with connect(store.wb.db_path) as db:
        rows = db.execute("SELECT session,card,channel FROM remake_image_job WHERE state='active' AND due<=?",
                          (time.time(),)).fetchall()
    for row in rows:
        try:
            state = store.load(row["session"])
            card = next((a for a in state["assets"] if a["id"] == row["card"]), None)
            if card:
                dispatch(store, state, card, row["channel"])
        except Rejected:
            continue
