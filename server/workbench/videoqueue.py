"""Persistent video dispatch queue. The elected dispatcher owns the live worker threads."""
from contextlib import contextmanager
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import threading
import time

from . import production_steps, videochannels
from .cloudtask import PollInterrupted, retry_token, timing
from .videoreview import MediaCallError, MediaSubmissionUnknown
from . import mediarequests
from .storage import canonical, file_sha256, sha256_bytes, write_atomic
from .local_credentials import LocalCredentials
from .h3rework import ManualFrameRetryError, WriterRevisionError, authorize_frame_retry
from . import filmedit, productionmusic, videosegment, videobudget, onlineworkflows, videoimports

VIDEO_STOP_STATES = {"cancelled": "已取消", "timed_out": "已超时"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS account(
 name TEXT PRIMARY KEY, site TEXT, instance TEXT, capacity INTEGER,
 pool TEXT, pool_capacity INTEGER, fingerprint TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS online_workflow(kind TEXT PRIMARY KEY,workflow TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS job(
 delivery TEXT, segment TEXT, state TEXT, deps TEXT, round INTEGER DEFAULT 0,
 changes TEXT DEFAULT '[]', account TEXT, error TEXT DEFAULT '', adopted TEXT,
 PRIMARY KEY(delivery,segment));
CREATE TABLE IF NOT EXISTS adaptive(delivery TEXT,segment TEXT,enabled INTEGER,PRIMARY KEY(delivery,segment));
CREATE TABLE IF NOT EXISTS recovery(delivery TEXT,segment TEXT,round INTEGER,phase TEXT,
 PRIMARY KEY(delivery,segment,round,phase));
CREATE TABLE IF NOT EXISTS cooldown(name TEXT PRIMARY KEY, until REAL);
CREATE TABLE IF NOT EXISTS media_retry(delivery TEXT,segment TEXT,round INTEGER,until REAL,attempts INTEGER,
 PRIMARY KEY(delivery,segment,round));
CREATE TABLE IF NOT EXISTS episode_control(delivery TEXT PRIMARY KEY, paused INTEGER, ended INTEGER NOT NULL DEFAULT 0);
"""


class _CancelWait:
    """Wait helper that wakes on process stop or director-ended delivery."""

    def __init__(self, queue, delivery):
        self.queue = queue
        self.delivery = delivery

    def is_set(self):
        return self.queue.stop.is_set() or self.queue.is_ended(self.delivery)

    def wait(self, timeout=None):
        if self.is_set():
            return True
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while not self.is_set():
            remaining = 0.5 if deadline is None else min(0.5, deadline - time.monotonic())
            if remaining <= 0:
                return self.is_set()
            if self.queue.stop.wait(remaining):
                return True
        return True


def safe_id(name):
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..")
        or Path(name).name != name
        or "\\" in name
    ):
        raise ValueError("无效的交付或分段名称")
    return name


def interrupted_upload(folder, error):
    """Recognize legacy upload timeouts, never an ambiguous video submission."""
    if error not in ("The write operation timed out", "The read operation timed out"):
        return False
    progress = production_steps.read_step(folder)
    if progress.get("label") != "工作台正在上传参考素材":
        return False
    path = folder / "trial.json"
    receipt = json.loads(path.read_bytes()) if path.is_file() else {}
    return (not receipt.get("task") and not receipt.get("nodeInfoList")
            and receipt.get("status") in (None, "uploading"))


def rejected_parameters(receipt):
    # Older attempts could be left at retry_ready by the no-replay parameter guard.
    return (receipt.get("binding", {}).get("protocol") == "fal-queue"
            and receipt.get("status") == "retry_ready" and not receipt.get("task")
            and bool(receipt.get("parameterError")))


def _retry_token(job, folder):
    receipt = folder / "trial.json"
    if not receipt.is_file() and job["round"] == 0:
        receipt = folder.parent / "prompt-revisions" / "frame-retry.json"
    return retry_token(receipt, job["round"], job["state"])


class VideoQueue:
    def __init__(self, data, credentials=None):
        self.data = Path(data).resolve()
        self.root = self.data / "video-production"
        self.credentials = credentials or LocalCredentials(self.data)
        self.running = {}
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = None

    @contextmanager
    def db(self):
        self.root.mkdir(exist_ok=True, parents=True)
        db = sqlite3.connect(self.root / "queue.sqlite", timeout=20)
        db.row_factory = sqlite3.Row
        try:
            db.executescript(SCHEMA + videochannels.SCHEMA + productionmusic.SCHEMA + videobudget.SCHEMA + videoimports.SCHEMA)
            cols = {r[1] for r in db.execute("PRAGMA table_info(episode_control)")}
            if "ended" not in cols:
                db.execute("ALTER TABLE episode_control ADD COLUMN ended INTEGER NOT NULL DEFAULT 0")
            acc_cols = {r[1] for r in db.execute("PRAGMA table_info(account)")}
            if "is_default" not in acc_cols:
                db.execute("ALTER TABLE account ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0")
            db.execute("BEGIN IMMEDIATE")
            onlineworkflows.initialize(db)
            yield db
            db.commit()
        finally:
            db.close()

    def account(
        self,
        name,
        site,
        instance,
        capacity,
        key="",
        pool="",
        pool_capacity=None,
    ):
        name, pool = name.strip(), pool.strip()
        if not name or site not in (
            "https://www.runninghub.cn",
            "https://www.runninghub.ai",
        ):
            raise ValueError("请填写账户别名和 RunningHub 站点")
        if (
            instance not in ("default", "plus", "ultra")
            or type(capacity) is not int
            or capacity < 1
        ):
            raise ValueError("请填写有效的档位和并发数")
        limit = pool_capacity if pool else capacity
        if type(limit) is not int or limit < 1:
            raise ValueError("共享账户的总并发必须是正整数")
        with self.db() as db:
            old = db.execute("SELECT * FROM account WHERE name=?", (name,)).fetchone()
            if key and (
                not key.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in key)
            ):
                raise ValueError("Key 格式无效")
            fp = (
                sha256_bytes(key.encode())[:16]
                if key
                else old["fingerprint"]
                if old
                else None
            )
            if not fp:
                raise ValueError("请提供本账户的 Key")
            if old and (site, instance, fp) != (
                old["site"],
                old["instance"],
                old["fingerprint"],
            ):
                if db.execute(
                    "SELECT 1 FROM soundtrack WHERE account=? AND state IN ('生成中','待核对','排队中')",
                    (name,),
                ).fetchone():
                    raise ValueError("账户还有已绑定的配乐任务")
                if db.execute(
                    "SELECT 1 FROM job WHERE account=? AND state IN ('排队中','生成中','待核对','需处理','已超时')",
                    (name,),
                ).fetchone():
                    raise ValueError("账户还有已绑定的云端任务")
            if db.execute(
                "SELECT 1 FROM account WHERE fingerprint=? AND name<>?", (fp, name)
            ).fetchone():
                raise ValueError("该 Key 已配置")
            db.execute(
                "INSERT INTO account(name,site,instance,capacity,pool,pool_capacity,fingerprint) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET site=excluded.site,instance=excluded.instance,capacity=excluded.capacity,"
                "pool=excluded.pool,pool_capacity=excluded.pool_capacity,fingerprint=excluded.fingerprint",
                (name, site, instance, capacity, pool, limit, fp),
            )
            if pool:
                db.execute(
                    "UPDATE account SET pool_capacity=? WHERE pool=?", (limit, pool)
                )
            if key:
                self.credentials.set("ADW_H3_KEY_" + fp.upper(), key)
        self.wake.set()

    def key(self, account):
        env = "ADW_H3_KEY_" + account["fingerprint"].upper()
        value = (
            self.credentials.get(env)
            or os.getenv(env)
            or self.credentials.get("RUNNINGHUB_API_KEY")
            or os.getenv("RUNNINGHUB_API_KEY", "")
        )
        return (
            value if sha256_bytes(value.encode())[:16] == account["fingerprint"] else ""
        )

    def directory(self, delivery, segment, round):
        return self.root / safe_id(delivery) / safe_id(segment) / f"round-{int(round)}"

    def workflows(self):
        with self.db() as db:
            return onlineworkflows.list_entries(db)

    def set_workflow(self, kind, workflow):
        with self.db() as db:
            onlineworkflows.save(db, kind, workflow)
            return onlineworkflows.list_entries(db)

    def accounts(self):
        with self.db() as db:
            return self.account_profiles(db)

    def set_default_account(self, name):
        name = (name or "").strip()
        with self.db() as db:
            if not db.execute("SELECT 1 FROM account WHERE name=?", (name,)).fetchone():
                raise ValueError(f"未找到 RunningHub 账户：{name}")
            db.execute("UPDATE account SET is_default=0")
            db.execute("UPDATE account SET is_default=1 WHERE name=?", (name,))
            profiles = self.account_profiles(db)
        self.wake.set()
        return profiles

    def account_profiles(self, db):
        rows = db.execute("SELECT * FROM account ORDER BY is_default DESC, name").fetchall()
        has_default = any(a["is_default"] for a in rows)
        return [
            dict(
                name=a["name"],
                site=a["site"],
                instance=a["instance"],
                capacity=a["capacity"],
                pool=a["pool"],
                poolCapacity=a["pool_capacity"],
                connected=bool(self.key(a)),
                isDefault=bool(a["is_default"]) if has_default else idx == 0,
            )
            for idx, a in enumerate(rows)
        ]

    def _account_wait(self, db, accounts, route):
        """Explain the dispatcher's capacity checks without changing queued jobs."""
        if route and route["channel"] != "h3":
            try:
                account = videochannels.account(self, db, route, remember_key=False)
            except ValueError as exc:
                return str(exc)
            name, pool = account["account"], account["pool"]
            used, shared = db.execute(
                "SELECT count(*) FILTER (WHERE fp=?),count(*) FILTER (WHERE pool=?) "
                "FROM video_assignment JOIN job USING(delivery,segment) WHERE state IN ('生成中','待核对')",
                (account["fingerprint"], pool)).fetchone()
            pool_capacity = account["pool_capacity"]
        else:
            if not accounts or not accounts[0]["connected"]:
                return "默认 RunningHub 账号未配置或密钥不可用"
            account = accounts[0]
            name, pool = account["name"], account["pool"]
            active = dict(db.execute(
                "SELECT account, count(*) FROM ("
                "SELECT account FROM job WHERE state IN ('生成中','待核对') UNION ALL "
                "SELECT account FROM soundtrack WHERE state IN ('生成中','待核对')) GROUP BY account"))
            used = active.get(name, 0)
            shared = sum(active.get(a["name"], 0) for a in accounts if a["pool"] == pool)
            pool_capacity = account["poolCapacity"]
        if db.execute("SELECT 1 FROM cooldown WHERE name=? AND until>?", (account["name"], time.time())).fetchone():
            return f"账号「{name}」正在等待云端名额，稍后自动派发"
        if used >= account["capacity"] or (pool and shared >= pool_capacity):
            return f"账号「{name}」并发已满，空出名额后自动派发"
        return ""

    def view(self, delivery):
        with self.db() as db:
            self.register_old_deliveries(db)
            budget = videobudget.limits(db, delivery)
            rows = db.execute(
                "SELECT * FROM job WHERE delivery=? ORDER BY rowid", (delivery,)
            ).fetchall()
            accounts = self.account_profiles(db)
            route = db.execute("SELECT * FROM video_route WHERE delivery=?", (delivery,)).fetchone()
            music = db.execute(
                "SELECT state,account,error,audio,handoff,task,attempted,COALESCE(json_extract(brief,'$.channel'),'suno') AS channel FROM soundtrack WHERE delivery=?",
                (delivery,),
            ).fetchone()
            control = db.execute(
                "SELECT paused, ended FROM episode_control WHERE delivery=?", (delivery,)
            ).fetchone()
            account_wait = ""
            if (not control or not (control["paused"] or control["ended"])) and any(
                    r["state"] == "排队中" and not r["error"] for r in rows):
                account_wait = self._account_wait(db, accounts, route)
            source_changes = videoimports.pending(db, delivery)
            imported = [dict(r) for r in db.execute('SELECT * FROM video_import WHERE delivery=? ORDER BY created_at', (delivery,))]
        from .expertrules import media_hold
        expert_hold = media_hold(self.data, delivery)
        paused = bool(expert_hold or (control and control["paused"]))
        ended = bool(control and control["ended"])
        service = videochannels.service_name(route["channel"], route["model"]) if route else None
        items = []
        for r in rows:
            item = dict(r)
            item['canImport'] = not videoimports.busy(self, r)
            item["canRetryExpert"] = (item["state"] in ("需处理", "待核对") and bool(mediarequests.pending_expert(
                self.directory(delivery, item["segment"], item["round"]) / "expert")))
            for k in ("deps", "changes"):
                item[k] = json.loads(item[k])
            folder = (
                self.data / item["adopted"]
                if item["adopted"]
                else self.directory(delivery, item["segment"], item["round"])
            )
            current = self.directory(delivery, item["segment"], item["round"])
            item["cloud"] = timing(current)
            item["action"] = ""
            if item["state"] == "已结束":
                item["action"] = "导演已结束制作"
            elif item["state"] in ("生成中", "审片中"):
                if ended:
                    item["action"] = "正在收束本轮在途任务"
                else:
                    item["action"] = production_steps.read_step(current).get("label", "")
                    if item["state"] == "生成中" and item["cloud"].get("task"):
                        if item["cloud"].get("phase") == "下载":
                            item["action"] = "工作台正在取回视频"
                        elif item["cloud"].get("observedOnly"):
                            item["action"] = "已开始跟踪视频任务"
                        else:
                            phase = item["cloud"].get("phase") or "等候视频"
                            item["action"] = f"{service or '视频服务'} 已接单，{phase}"
                    elif not item["action"]:
                        item["action"] = "工作台正在准备本轮视频" if item["state"] == "生成中" else "视频已取回，等待审片"
            ledger = folder / "bindings.json"
            record = json.loads(ledger.read_bytes()) if ledger.is_file() else {}
            item["bindings"] = record.get("bindings", [])
            item["skipped"] = record.get("skipped", [])
            if item["state"] in ("需处理", "待核对", "已超时", "已取消") and not ended and not item["canRetryExpert"]:
                item["retryToken"] = _retry_token(item, current)
                receipt = current / "trial.json"
                saved = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
                binding = saved.get("binding", {})
                status = videosegment.video_query_status(saved)
                if status in ("cloud_failed", "rejected", "cancelled") or rejected_parameters(saved):
                    item["canResubmitVideo"] = True
                    if binding.get("protocol") != "fal-queue" and str(saved.get("code")) == "821":
                        name = f"账号「{item['account']}」" if item["account"] else "RunningHub 账号"
                        item["error"] = f"{name}付费积分不足（821），补充积分后可直接重试。"
                elif item["state"] == "需处理" and not saved.get("task") and (
                        not saved or status in ("uploading", "retry_ready", "capacity")):
                    item["canRetryPreparation"] = True
                    if (item["error"] or "").startswith("承接改稿已用完本轮补正。"):
                        item["error"] = "承接改稿未完成，可手动重试本段。" + item["error"].split("。", 2)[-1]
                if item.get("canResubmitVideo") and binding.get("protocol") == "fal-queue":
                    from .falvideo import prompt_limit
                    item["parameterRejected"] = bool(saved.get("parameterError"))
                    limit = prompt_limit(binding, {})
                    length = len(saved.get("prompt", ""))
                    if limit and length > limit:
                        item["error"] = (f"实投提示词共 {length} 字符，平台上限 {limit}，超出 {length-limit}。"
                                         "重新生成时只精简系统承接说明，仍超限则不提交。")
            report = folder / "expert/visual-review.json"
            if report.is_file():
                item["review"] = json.loads(report.read_bytes())["visualReview"]
            item["reworks"] = []
            item['sourceChanges'] = [r['source'] for r in source_changes if r['segment'] == item['segment']]
            item['imports'] = [dict(id=r['id'], filename=r['filename'], duration=r['duration'],
                                    createdAt=r['created_at'], selected=r['folder'] == item['adopted'])
                               for r in imported if r['segment'] == item['segment']]
            item['onlineVersions'] = [n for n in range(item['round'] + 1)
                                      if (self.directory(delivery, item['segment'], n) / 'result.mp4').is_file()]
            for number, change in enumerate(item["changes"], start=1):
                source = self.directory(delivery, item["segment"], number-1)
                receipt = source / "expert/visual-review.json"
                review = json.loads(receipt.read_bytes())["visualReview"] if receipt.is_file() else {}
                item["reworks"].append(dict(number=number, change=change, review=review))
            item.pop("adopted")
            items.append(item)
        by_segment = {j["segment"]: j for j in items}
        for item in items:
            if item["state"] == "排队中":
                waiting = [by_segment.get(dep["source"], {}) for dep in item["deps"]
                           if by_segment.get(dep["source"], {}).get("state") not in ("已采用", "已出片待选剪")]
                pending = {j["segment"] for j in waiting if j}
                reasons = [dep["source"] + "：" + dep["note"]
                           + ("（" + by_segment[dep["source"]]["error"] + "）" if by_segment[dep["source"]]["error"] else "")
                           for dep in item["deps"] if dep["source"] in pending]
                wait = account_wait if not paused and not ended else ""
                item["action"] = "等待 " + "；".join(reasons) if reasons else item["error"] or wait or "等待派发"
            if item['sourceChanges']:
                item['action'] = '承接来源已替换，请查看本段与新来源是否接得上：' + '、'.join(item['sourceChanges'])
        if music:
            music = dict(music, cloud=timing(self.root / delivery / "music"))
            music["audioReady"] = bool(music.get("audio") and music["state"] == "已就绪")
            music["action"] = music["state"]
            if music["audioReady"]:
                from .music_listening import status
                music["listening"], music["action"] = status(self, delivery, music["audio"])
            music["listened"] = bool(music.get("listening"))
            if music["state"] == "生成中":
                if music["task"]:
                    music["action"] = "工作台正在取回配乐" if music["cloud"].get("phase")=="下载" else "配乐服务已接单"
                else:
                    music["action"] = "配乐提交结果待确认" if music["attempted"] else "工作台正在准备配乐"
            if music["channel"] == "sound":
                music["task"] = None  # Sound receipts remain private to the worker.
        cut = filmedit.status((self.data/music["handoff"]).parent) if music and music["handoff"] else {}
        if cut.get("published") and not (self.data/music["handoff"]).with_name("final.mp4").is_file():
            cut["published"] = None
            if cut.get("state") == "已出片":
                cut["state"] = "等待恢复成片文件"
        from .expertrules import media_editions
        max_slots = route["max_images"] if route else 9
        if not route and not rows and (self.data / "workbench.sqlite").is_file():
            with sqlite3.connect((self.data / "workbench.sqlite").as_uri() + "?mode=ro", uri=True) as db:
                row = db.execute("SELECT relpath FROM delivery WHERE id=? AND state='deliverable'", (delivery,)).fetchone()
            if row and (self.data / row[0] / "episode.json").is_file():
                max_slots = videochannels.max_images(json.loads((self.data / row[0] / "episode.json").read_bytes()))
        from .generationids import delivery_rows
        display_ids = {s["id"]:s["displayId"] for s in delivery_rows(self.data,delivery) if s.get("displayId")}
        return dict(displayIds=display_ids, maxImageSlots=max_slots, videoService=service, jobs=items, cut=cut, editions=media_editions(self.data,delivery), expertRuleHold=expert_hold, budget=budget, accounts=accounts, paused=paused, ended=ended, music=music)

    def segments(self, delivery):
        safe_id(delivery)
        with sqlite3.connect(
            (self.data / "workbench.sqlite").as_uri() + "?mode=ro", uri=True
        ) as db:
            row = db.execute(
                "SELECT relpath FROM delivery WHERE id=? AND state='deliverable'",
                (delivery,),
            ).fetchone()
        if not row:
            raise ValueError("请选择有效的图文交付")
        data = json.loads((self.data / row[0] / "episode.json").read_bytes())
        return [s["id"] for s in data["segments"]]

    def register_old_deliveries(self, db):
        missing = list(
            db.execute(
                "SELECT DISTINCT j.delivery FROM job j LEFT JOIN video_scope s USING(delivery) "
                "WHERE s.delivery IS NULL"
            )
        )
        for (delivery,) in missing:
            videobudget.register(self, db, delivery, self.segments(delivery))

        videobudget.reconcile(self, db)

    def enqueue(self, delivery, segment, dependencies):
        self.enqueue_batch(delivery, [dict(segment=segment, dependencies=dependencies)])

    def enqueue_batch(self, delivery, items, *, whole_episode=False, respect_pause=False):
        from .videoplan import material

        safe_id(delivery)
        from .filmauto import delivery_skips_video
        if delivery_skips_video(self.data / "workbench.sqlite", delivery):
            raise ValueError("本集已选择不生成视频")
        slots, read = material(self.data, delivery)
        episode = read("episode.json") if read else {}
        if episode.get("skipVideoGeneration"):
            raise ValueError("本集已选择不生成视频")
        music = productionmusic.brief(episode) if whole_episode else None
        if whole_episode and set(slots) != {i["segment"] for i in items}:
            raise ValueError("整集派发需要完整分段清单")
        if not items or len({i["segment"] for i in items}) != len(items):
            raise ValueError("请选择要排队的分段")
        with self.db() as db:
            ctrl = db.execute("SELECT paused, ended FROM episode_control WHERE delivery=?", (delivery,)).fetchone()
            if ctrl and ctrl["ended"]:
                if respect_pause:
                    raise PollInterrupted()
                raise ValueError("本集制作已结束，无法再次派发")
            if respect_pause and ctrl and ctrl["paused"]:
                raise PollInterrupted()
            self.register_old_deliveries(db)
            max_images = videochannels.bind(self, db, delivery, episode)
            videobudget.register(self, db, delivery, slots)
            if music:
                other = db.execute(
                    "SELECT m.delivery FROM soundtrack m JOIN video_scope s USING(delivery) "
                    "WHERE s.episode=(SELECT episode FROM video_scope WHERE delivery=?) AND m.delivery<>?",
                    (delivery, delivery),
                ).fetchone()
                if other:
                    raise ValueError("本集已有整集制作任务与配乐")
                db.execute(
                    "INSERT OR IGNORE INTO soundtrack(delivery,brief,state) VALUES(?,?,'排队中')",
                    (delivery, json.dumps(music, ensure_ascii=False)),
                )
            for item in items:
                segment = item["segment"]
                if (
                    music
                    and db.execute(
                        "SELECT 1 FROM job WHERE delivery=? AND segment=?",
                        (delivery, segment),
                    ).fetchone()
                ):
                    continue
                allowed = min(max_images, getattr(slots, "limits", {}).get(segment, max_images))
                deps = self.validate_deps(slots, segment, item["dependencies"], allowed)
                old = db.execute(
                    "SELECT * FROM job WHERE delivery=? AND segment=?",
                    (delivery, segment),
                ).fetchone()
                frozen = (
                    (
                        self.directory(delivery, segment, old["round"]) / "trial.json"
                    ).exists()
                    if old
                    else False
                )
                if (
                    old
                    and old["deps"] != deps
                    and (old["state"] not in ("需处理", "排队中") or frozen)
                ):
                    raise ValueError(segment + " 已派发，本轮参考已固定")
                if not old or old["state"] == "排队中" and not frozen:
                    db.execute(
                        "INSERT OR REPLACE INTO adaptive VALUES(?,?,?)",
                        (delivery, segment, int(item.get("automatic", False))),
                    )
                db.execute(
                    "INSERT INTO job(delivery,segment,state,deps) VALUES(?,?,'排队中',?) ON CONFLICT(delivery,segment) DO UPDATE SET deps=excluded.deps",
                    (delivery, segment, deps),
                )
        self.wake.set()

    @staticmethod
    def validate_deps(slots_by_segment, segment, dependencies, max_images=9):
        order = list(slots_by_segment)
        if segment not in order or not isinstance(dependencies, list):
            raise ValueError("分段不在这份交付中")
        slots = set()
        for dep in dependencies:
            src, slot, sec = dep["source"], dep["slot"], dep.get("seconds")
            if (
                src not in order[: order.index(segment)]
                or type(slot) is not int
                or not 1 <= slot <= max_images
                or slot in slots
            ):
                raise ValueError("请从较早的分段选择来源，且每个替换图位只能绑定一次")
            if sec is not None and (
                type(sec) not in (int, float) or not math.isfinite(sec) or sec < 0
            ):
                raise ValueError("来源帧时间无效")
            if not isinstance(dep["note"], str) or not dep["note"].strip():
                raise ValueError("请说明需要继承的画面状态")
            refs = slots_by_segment[segment]
            if slot <= len(refs) and refs[slot - 1]["protected"]:
                raise ValueError("请保留固定身份图和分镜九宫格")
            dep["seconds"] = sec
            slots.add(slot)
        appended = sorted(
            slot for slot in slots if slot > len(slots_by_segment[segment])
        )
        if appended and appended != list(
            range(len(slots_by_segment[segment]) + 1, appended[-1] + 1)
        ):
            raise ValueError("请从第一个空位开始连续追加状态图")
        return json.dumps(dependencies, ensure_ascii=False, sort_keys=True)

    def adopt_trial(self, delivery, segment):
        if segment not in self.segments(delivery):
            raise ValueError("试片不属于本次交付")
        folder = self.data / "video-trials" / safe_id(delivery) / safe_id(segment)
        report = json.loads((folder / "expert/visual-review.json").read_bytes())
        receipt = json.loads((folder / "trial.json").read_bytes())
        if (
            receipt["binding"]["delivery"] != delivery
            or receipt["binding"]["segment"] != segment
            or report["visualReview"]["decision"] == "局部返工"
            or file_sha256(folder / "result.mp4") != report["evidence"]["sha256"]
            or receipt["sha256"] != report["evidence"]["sha256"]
        ):
            raise ValueError("试片缺少对应版本的通过评审")
        with self.db() as db:
            self.register_old_deliveries(db)
            videobudget.register(self, db, delivery, self.segments(delivery))
            error = videobudget.reserve(db, delivery, segment, 0)
            if error:
                raise ValueError(error)
            videobudget.mark(db,delivery,segment,0,"success")
            db.execute(
                "INSERT OR IGNORE INTO job(delivery,segment,state,deps,adopted) VALUES(?,?,'已采用','[]',?)",
                (delivery, segment, str(folder.relative_to(self.data))),
            )
        self.wake.set()

    def media_folder(self, delivery, segment, version):
        safe_id(delivery)
        safe_id(segment)
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM job WHERE delivery=? AND segment=?", (delivery, segment)
            ).fetchone()
        if not row:
            raise ValueError("找不到该视频段")
        if version == "adopted" and row["adopted"]:
            return self.data / row["adopted"]
        if version.isdecimal() and 0 <= int(version) <= row["round"]:
            return self.directory(delivery, segment, int(version))
        with self.db() as db:
            imported = db.execute('SELECT folder FROM video_import WHERE delivery=? AND segment=? AND id=?',
                                  (delivery, segment, version)).fetchone()
        if imported:
            return self.data / imported['folder']
        raise ValueError("没有这个版本")

    def reference_frame(self, delivery, segment, slot):
        with self.db() as db:
            row = db.execute(
                "SELECT round,adopted FROM job WHERE delivery=? AND segment=?",
                (delivery, segment),
            ).fetchone()
        if not row:
            raise ValueError("找不到本段")
        folder = self.media_folder(
            delivery, segment, "adopted" if row["adopted"] else str(row["round"])
        )
        ledger = json.loads((folder / "bindings.json").read_bytes())
        binding = next((b for b in ledger["bindings"] if b["slot"] == slot), None)
        if not binding:
            raise ValueError("该位置没有跨段状态图")
        source = self.media_folder(delivery, binding["source"], "adopted")
        for meta in source.glob("state-frame-*.png.json"):
            m = json.loads(meta.read_bytes())
            if (m["imageHash"], m["sourceHash"]) == (
                binding["imageHash"],
                binding["sourceHash"],
            ):
                path = source / safe_id(m["file"])
                if file_sha256(path) == m["imageHash"]:
                    return path
        raise ValueError("找不到该轮实际使用的原帧")

    def adopt_round(self, delivery, segment, round_no):
        folder = self.media_folder(delivery, segment, str(round_no))
        report = json.loads((folder / "expert/visual-review.json").read_bytes())
        if file_sha256(folder / "result.mp4") != report["evidence"]["sha256"]:
            raise ValueError("视频与评审不相符")
        with self.db() as db:
            if not db.execute(
                "UPDATE job SET state='已采用',adopted=?,error='' WHERE delivery=? AND segment=? AND state IN ('待导演决定','需处理','排队中')",
                (str(folder.relative_to(self.data)), delivery, segment),
            ).rowcount:
                raise ValueError("请在当前生成和审片结束后采用")
        self.wake.set()

    def is_ended(self, delivery):
        path = self.root / "queue.sqlite"
        if not path.is_file():
            return False
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(episode_control)")}
            if "ended" not in cols:
                return False
            return bool(db.execute("SELECT 1 FROM episode_control WHERE delivery=? AND ended=1", (delivery,)).fetchone())

    def stop_signal(self, delivery):
        return _CancelWait(self, delivery)

    def pause(self, delivery, value, expected_hold=None, release_text=None):
        safe_id(delivery)
        if not value and not self.is_ended(delivery):
            from .expertrules import media_hold, inspect_imports
            held = media_hold(self.data, delivery, expected=expected_hold, instruction=release_text)
            if held and not expected_hold:
                raise ValueError('请先核对页面显示的专家暂停成果和版号')
            if inspect_imports(self.data, delivery):
                self.wake.set()
                return
        with self.db() as db:
            ctrl = db.execute("SELECT paused,ended FROM episode_control WHERE delivery=?", (delivery,)).fetchone()
            if ctrl and ctrl["ended"]:
                if not value:
                    raise ValueError("本集制作已结束，无法继续派发")
                return
            if not value:
                for job in db.execute('SELECT * FROM job WHERE delivery=?', (delivery,)).fetchall():
                    if job['state'] not in ('需处理', '待核对', '审片中'):
                        continue
                    folder = self.directory(delivery, job['segment'], job['round'])
                    resumed = self._authorize_segment_recovery(db, job, folder)
                    if resumed:
                        db.execute("UPDATE job SET state=?,error='' WHERE delivery=? AND segment=?",
                                   (resumed, delivery, job['segment']))
                        db.execute('UPDATE media_retry SET until=0 WHERE delivery=? AND segment=? AND round=?',
                                   (delivery, job['segment'], job['round']))
                finecut_dir = self.root / delivery / 'finecut'
                if filmedit.status(finecut_dir).get('state') == '修改受阻' or mediarequests.pending_media(finecut_dir):
                    filmedit.authorize_recovery(finecut_dir)
            db.execute(
                "INSERT INTO episode_control(delivery,paused,ended) VALUES(?,?,0) "
                "ON CONFLICT(delivery) DO UPDATE SET paused=excluded.paused",
                (delivery, int(value)),
            )
        self.wake.set()

    def _segment_pre_submit_pending(self, db, job, folder):
        items = []
        for target in (folder / 'rework-confirmation', folder / 'missing-continuity', folder.parent / 'prompt-revisions'):
            items.extend(mediarequests.pending_media(target))
        for dep in json.loads(job['deps']):
            src = db.execute("SELECT adopted FROM job WHERE delivery=? AND segment=?",
                             (job['delivery'], dep['source'])).fetchone()
            if src and src['adopted']:
                for target, purpose in mediarequests.pending_media(self.data / src['adopted'] / 'expert'):
                    if purpose == 'video_state':
                        items.append((target, purpose))
        return items

    def _authorize_segment_recovery(self, db, job, folder):
        """Called only by a director retry/resume, never by the dispatcher."""
        pending_expert = mediarequests.pending_media(folder / 'expert')
        pending_pre = self._segment_pre_submit_pending(db, job, folder)
        if not pending_expert and not pending_pre:
            return None
        worker = self.running.get((job['delivery'], job['segment']))
        if worker and worker.is_alive():
            return None
        receipt = folder / 'trial.json'
        saved = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
        if pending_expert:
            if saved.get('status') in ('submitting', 'submitted', 'query_error'):
                raise ValueError('须先找回原视频，不能把未知的视频生成请求当作审片重新提交')
            if any(purpose != 'limit_decision' for _, purpose in pending_expert):
                if saved.get('status') != 'downloaded' or file_sha256(folder / 'result.mp4') != saved.get('sha256'):
                    raise ValueError('须先找回原视频，不能把未知的视频生成请求当作审片重新提交')
                mediarequests.authorize_media_retries(folder / 'expert')
                return '审片中'
            mediarequests.authorize_media_retries(folder / 'expert')
            return '排队中'
        if saved.get('task') or saved.get('status') in ('submitting', 'submitted', 'query_error', 'downloaded'):
            raise ValueError('须先找回原视频，不能把未知的视频生成请求当作审片重新提交')
        for target, purpose in pending_pre:
            mediarequests.authorize_retry(target, purpose)
        if not saved and job["round"] == 0 and any(purpose == "revise" for _, purpose in pending_pre):
            authorize_frame_retry(folder.parent)
        return '排队中'

    def end(self, delivery):
        safe_id(delivery)
        with self.db() as db:
            db.execute(
                "INSERT INTO episode_control(delivery,paused,ended) VALUES(?,1,1) "
                "ON CONFLICT(delivery) DO UPDATE SET paused=1,ended=1",
                (delivery,),
            )
            db.execute("DELETE FROM media_retry WHERE delivery=?", (delivery,))
            self.running = {k: v for k, v in self.running.items() if v.is_alive()}
            for row in db.execute("SELECT segment,state FROM job WHERE delivery=?", (delivery,)).fetchall():
                if row["state"] in ("已采用", "已出片待选剪", "已止损", "已结束"):
                    continue
                if (delivery, row["segment"]) in self.running:
                    continue
                db.execute(
                    "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=?",
                    (delivery, row["segment"]),
                )
            music = db.execute(
                "SELECT state,handoff FROM soundtrack WHERE delivery=?", (delivery,)
            ).fetchone()
            if music and music["state"] not in ("已就绪", "已结束") and (delivery, None) not in self.running:
                db.execute(
                    "UPDATE soundtrack SET state='已结束',error='导演已结束制作' WHERE delivery=?",
                    (delivery,),
                )
            if music and music["handoff"]:
                folder = (self.data / music["handoff"]).parent
                receipt = filmedit.status(folder)
                if receipt and receipt.get("state") not in ("已出片", "已结束"):
                    write_atomic(
                        folder / "render.json",
                        canonical(
                            dict(
                                receipt,
                                state="已结束",
                                endedAt=time.time(),
                                action="已结束制作",
                                retryAt=0,
                            )
                        ),
                    )
        self.wake.set()

    def update(self, job, state, **fields):
        updates = {"state": state, **fields}
        with self.db() as db:
            if self._ended_in(db, job["delivery"]):
                db.execute(
                    "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=? AND state NOT IN ('已采用','已出片待选剪','已止损')",
                    (job["delivery"], job["segment"]),
                )
                return
            db.execute(
                "UPDATE job SET "
                + ", ".join(k + "=?" for k in updates)
                + " WHERE delivery=? AND segment=?",
                (*updates.values(), job["delivery"], job["segment"]),
            )
        self.wake.set()

    @staticmethod
    def _record_video_stop(db, job, result):
        key = (job["delivery"], job["segment"], job["round"])
        # A local timeout leaves the remote outcome unknown and its round reserved.
        if result == "cancelled":
            videobudget.mark(db, *key, "failed")
        message = videosegment.VIDEO_QUERY_MESSAGES[result]
        if result == "cancelled" and db.execute(
            "SELECT 1 FROM video_route WHERE delivery=? AND channel<>'h3'", (job["delivery"],)
        ).fetchone():
            message = "视频服务已取消原任务"
        job.update(state=VIDEO_STOP_STATES[result], error=message)
        db.execute("UPDATE job SET state=?,error=? WHERE delivery=? AND segment=? AND round=?",
                   (job["state"], job["error"], *key))

    def dispatch(self):
        with self.db() as db:
            self.register_old_deliveries(db)
            jobs = [dict(r) for r in db.execute("SELECT * FROM job ORDER BY rowid")]
            paused = {
                r[0]
                for r in db.execute(
                    "SELECT delivery FROM episode_control WHERE paused=1 OR ended=1"
                )
            }
            from .expertrules import held_deliveries
            expert_paused = held_deliveries(self.data)
            paused.update(expert_paused)
            ended = {
                r[0]
                for r in db.execute(
                    "SELECT delivery FROM episode_control WHERE ended=1"
                )
            }
            for job in jobs:
                if job["state"] == "待核对" and job["delivery"] not in ended:
                    worker = self.running.get((job["delivery"], job["segment"]))
                    if not (worker and worker.is_alive()):
                        result = videosegment.reconcile_waiting_video(
                            self.directory(job["delivery"], job["segment"], job["round"]))
                        if result:
                            self._record_video_stop(db, job, result)
                if (job["delivery"] not in paused and job["state"] == "需处理"
                        and interrupted_upload(self.directory(job["delivery"], job["segment"], job["round"]), job["error"])):
                    job.update(state="排队中", error="上传超时，接续未完成素材，保留已上传结果")
                    db.execute("UPDATE job SET state=?,error=? WHERE delivery=? AND segment=?",
                               (job["state"], job["error"], job["delivery"], job["segment"]))
                if (job["delivery"] not in paused and job["state"] == "需处理" and (job["error"] or "").startswith("写稿人补修后仍未通过：")
                        and not (self.directory(job["delivery"], job["segment"], job["round"]) / "trial.json").exists()):
                    job.update(state="排队中", error="等待写稿 AI 接续本轮局部返修")
                    db.execute("UPDATE job SET state=?,error=? WHERE delivery=? AND segment=?",
                               (job["state"], job["error"], job["delivery"], job["segment"]))
            stopped = {
                (j["delivery"], j["segment"])
                for j in jobs
                if j["state"] in ("已止损", "承接受阻")
            }
            for j in jobs:
                if j["state"] != "排队中" or j["delivery"] in ended:
                    continue
                blocked = [
                    d["source"]
                    for d in json.loads(j["deps"])
                    if (j["delivery"], d["source"]) in stopped
                ]
                if blocked:
                    j["state"] = "承接受阻"
                    db.execute(
                        "UPDATE job SET state=?,error=? WHERE delivery=? AND segment=?",
                        (
                            j["state"],
                            "来源段未通过审片：" + "、".join(blocked),
                            j["delivery"],
                            j["segment"],
                        ),
                    )
                    stopped.add((j["delivery"], j["segment"]))
            productionmusic.advance(self, db)
            music_jobs = [
                dict(r, segment=None, deps="[]", adopted=None)
                for r in db.execute(
                    "SELECT delivery,state,account,task,json_extract(brief,'$.channel') AS channel FROM soundtrack WHERE state IN ('排队中','生成中','待核对') ORDER BY rowid"
                )
            ]
            jobs = music_jobs + jobs
            accounts = [
                dict(a)
                for a in db.execute(
                    "SELECT name,site,instance,capacity,pool,pool_capacity,fingerprint,is_default FROM account ORDER BY is_default DESC, name"
                )
            ]
            self.running = {k: v for k, v in self.running.items() if v.is_alive()}
            active = {
                a["name"]: sum(
                    j["state"] in ("生成中", "待核对") and j["account"] == a["name"]
                    for j in jobs
                )
                for a in accounts
            }
            adopted = {
                (j["delivery"], j["segment"]): self.data / j["adopted"]
                for j in jobs
                if j["adopted"]
            }
            changed_joins = {(r['delivery'], r['segment']) for r in db.execute(
                'SELECT delivery,segment FROM video_source_change WHERE resolved=0')}
            adopted = {key: path for key, path in adopted.items() if key not in changed_joins}
            cooldown = {
                r["name"]
                for r in db.execute(
                    "SELECT name FROM cooldown WHERE until>?", (time.time(),)
                )
            }
            workflows = dict(db.execute("SELECT kind,workflow FROM online_workflow"))
            deferred={(r["delivery"],r["segment"],r["round"]) for r in db.execute("SELECT * FROM media_retry WHERE until>?",(time.time(),))}
            routes = {r["delivery"]: r for r in db.execute("SELECT * FROM video_route WHERE channel<>'h3'")}
            active_fal = list(db.execute(
                "SELECT fp,pool FROM video_assignment JOIN job USING(delivery,segment) WHERE state IN ('生成中','待核对')"))
            launches = []
            for job in jobs:
                ident = (job["delivery"], job["segment"])
                if ident in self.running or (ident[0],ident[1],job.get("round")) in deferred or job["state"] not in ("排队中", "生成中", "审片中"):
                    continue
                if ident[0] in paused:
                    if ident[0] not in expert_paused or ident[0] in ended or job['state'] != '生成中':
                        continue
                    if job['segment'] is None:
                        submitted = job.get('task')
                    else:
                        receipt = self.directory(*ident,job['round'])/'trial.json'
                        submitted = receipt.is_file() and json.loads(receipt.read_bytes()).get('task')
                    if not submitted:
                        continue
                    job['receiveOnly'] = True
                if ident[0] in ended:
                    continue
                if job["state"] == "生成中" and job["segment"] is not None and not job.get("receiveOnly"):
                    receipt = self.directory(*ident, job["round"]) / "trial.json"
                    if receipt.is_file() and json.loads(receipt.read_bytes()).get("status") == "timed_out":
                        job["receiveOnly"] = True
                if job['state'] == '排队中' and ident in changed_joins:
                    continue
                # If a source produced video but has no usable frame, keep the target's original reference.
                deps = [] if job.get("receiveOnly") else json.loads(job["deps"])
                if any((ident[0], d["source"]) not in adopted for d in deps):
                    continue
                account = None
                if job["segment"] is None and job.get("channel") == "sound":
                    if job["state"] == "排队中":
                        db.execute("UPDATE soundtrack SET state='生成中',error='' WHERE delivery=?", (ident[0],))
                    launches.append((ident, job, None, [], {}))
                    continue
                route = routes.get(ident[0]) if job["segment"] is not None else None
                if route and job["state"] in ("排队中", "生成中"):
                    path = self.directory(*ident, job["round"]) / "trial.json"
                    try:
                        saved = json.loads(path.read_bytes()) if path.is_file() else None
                        account = videochannels.account(self, db, route, saved)
                    except ValueError as exc:
                        db.execute("UPDATE job SET state='需处理',error=? WHERE delivery=? AND segment=?",
                                   (str(exc), *ident))
                        continue
                    if saved and saved.get("task"):
                        job["receiveOnly"] = True
                if job["state"] == "排队中":
                    if route:
                        fp, pool = account["fingerprint"], account["pool"]
                        if (account["name"] in cooldown or sum(a == fp for a, _ in active_fal) >= account["capacity"]
                                or pool and sum(p == pool for _, p in active_fal) >= account["pool_capacity"]):
                            continue
                    else:
                        # Suno uses the RunningHub default, independently of the video connection.
                        if not accounts:
                            continue
                        account = accounts[0]
                        name = account["name"]
                        if not self.key(account) or name in cooldown or active[name] >= account["capacity"]:
                            continue
                        if account["pool"] and sum(active[a["name"]] for a in accounts
                                                   if a["pool"] == account["pool"]) >= account["pool_capacity"]:
                            continue
                    if job["segment"] is not None:
                        reason = videobudget.reserve(
                            db, ident[0], ident[1], job["round"]
                        )
                        if reason:
                            launches.append((ident,dict(job,limitReason=reason),None,[],{}))
                            continue
                    job.update(state="生成中", account=account["name"])
                    if job["segment"] is None:
                        db.execute(
                            "UPDATE soundtrack SET state='生成中',account=?,error='',brief=json_set(brief,'$.workflow',"
                            "COALESCE(json_extract(brief,'$.workflow'),?)) WHERE delivery=?",
                            (account["name"], workflows["suno"], ident[0]),
                        )
                    else:
                        db.execute(
                            "UPDATE job SET state='生成中',account=?,error='' WHERE delivery=? AND segment=?",
                            (account["name"], *ident),
                        )
                    if route:
                        db.execute("INSERT OR REPLACE INTO video_assignment VALUES(?,?,?,?)", (*ident, fp, pool))
                        active_fal.append((fp, pool))
                    else:
                        active[account["name"]] += 1
                elif job["state"] == "生成中" and not route:
                    account = next(
                        (
                            a
                            for a in accounts
                            if a["name"] == job["account"] and self.key(a)
                        ),
                        None,
                    )
                    if not account:
                        continue
                if account:
                    if not route:
                        account = dict(account, key=self.key(account))
                    if job["segment"] is not None:
                        job["workflow"] = route["model"] if route else workflows["h3"]
                sources = {d["source"]: adopted[(ident[0], d["source"])] for d in deps}
                launches.append((ident, job, account, deps, sources))
        for ident, job, account, deps, sources in launches:
            if job.get("limitReason"):
                t=threading.Thread(target=self.resume_final_decision,args=(job,),daemon=True)
            elif job["segment"] is None:
                t = threading.Thread(
                    target=productionmusic.generate,
                    args=(self, job, account),
                    daemon=True,
                )
            else:
                t = threading.Thread(
                    target=self.execute, args=(job, account, deps, sources), daemon=True
                )
            self.running[ident] = t
            t.start()

    def future_refs(self, delivery, segment):
        from .videoplan import material

        with self.db() as db:
            targets = {
                r[0]: json.loads(r[1])
                for r in db.execute(
                    "SELECT j.segment,j.deps FROM job j JOIN adaptive a USING(delivery,segment) WHERE j.delivery=? AND a.enabled=1 AND j.state='排队中' AND j.account IS NULL",
                    (delivery,),
                )
            }
        if not targets:
            return {}
        slots, _ = material(self.data, delivery)
        later = list(slots)[list(slots).index(segment) + 1 :]
        return {s: dict(references=slots[s], planned=targets[s],
                        **({"maxImages": slots.limits[s]} if getattr(slots, "limits", {}).get(s) is not None else {}))
                for s in later if s in targets}

    @staticmethod
    def _ended_in(db, delivery):
        return bool(
            db.execute(
                "SELECT 1 FROM episode_control WHERE delivery=? AND ended=1", (delivery,)
            ).fetchone()
        )

    def defer_media(self,job,state,error):
        with self.db() as db:
            if self._ended_in(db, job["delivery"]):
                db.execute(
                    "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=? AND state NOT IN ('已采用','已出片待选剪','已止损')",
                    (job["delivery"], job["segment"]),
                )
                return
            key=(job["delivery"],job["segment"],job["round"])
            prior=db.execute("SELECT attempts FROM media_retry WHERE delivery=? AND segment=? AND round=?",key).fetchone()
            tries=prior[0]+1 if prior else 1
            db.execute("INSERT OR REPLACE INTO media_retry VALUES(?,?,?,?,?)",(*key,time.time()+min(300,10*2**min(tries,5)),tries))
            db.execute("UPDATE job SET state=?,error=? WHERE delivery=? AND segment=? AND round=?",
                       (state,"等待自动重试 · "+str(error)[:300],*key))

    def resume_final_decision(self,job):
        try:
            self.decide_final_version(job,job["limitReason"])
        except MediaSubmissionUnknown as exc:
            self.update(job, '需处理', error=str(exc))
        except (MediaCallError,TimeoutError,ConnectionError) as exc:
            self.defer_media(job,"排队中",exc)
        except (ValueError,OSError) as exc:
            self.update(job,"需处理",error=str(exc)[:350])

    def decide_final_version(self, job, reason):
        from .videoreview import media_verdict
        delivery, segment = job["delivery"], job["segment"]
        # A legacy cursor may still point at the pre-upgrade final-choice step.
        with self.db() as db:
            budget=videobudget.limits(db,delivery)
            if budget and budget['counts'].get(segment,0)>=1+videobudget.MAX_REWORKS_PER_SEGMENT:
                latest=db.execute("""SELECT round FROM video_round_state WHERE delivery=? AND segment=?
                    AND state='success' ORDER BY round DESC LIMIT 1""",(delivery,segment)).fetchone()
                if not latest:
                    raise ValueError("本段已满额，须核对原交付的采用视频")
                current=db.execute("SELECT state,adopted FROM job WHERE delivery=? AND segment=?",
                                   (delivery,segment)).fetchone()
                if current and current['state']=='已采用' and current['adopted']:
                    return
            else:
                latest=None
        if latest:
            folder=self.directory(delivery,segment,latest[0])
            chosen=videosegment.release_video(self.data,delivery,segment,folder)
            return self.finish(job,folder,chosen,[])
        versions={}
        for number in range(job["round"]+1):
            folder=self.directory(delivery,segment,number)
            path=folder/"expert/visual-review.json"
            if not path.is_file() or not (folder/"result.mp4").is_file():
                continue
            report=json.loads(path.read_bytes())
            if report["evidence"]["sha256"]==file_sha256(folder/"result.mp4"):
                versions[number]=dict(duration=report["media"]["format"]["duration"],review=report["visualReview"],
                                      sha256=report["evidence"]["sha256"],script=report["evidence"]["brief"].get("script",[]))
        if not versions:
            self.update(job,"已止损",adopted=None,error=reason+"，尚无已审原片")
            return
        props=dict(round={"enum":list(versions)},action={"enum":["采用可用区间","保留全段交精剪","素材无法交片"]},reason={"type":"string","minLength":1})
        schema=dict(type="object",properties=props,required=list(props),additionalProperties=False)
        verdict=media_verdict(self.data,delivery,"expert","limit_decision",self.directory(delivery,segment,job["round"])/"expert",
            "返工名额已用尽。对照每版实际审片、时段与剧本选定本段最终去向。有对白、画面可用于交代剧情时可选保留全段交精剪，并交代画面缺陷。无可用画面时明确素材无法交片。"+json.dumps(versions,ensure_ascii=False),schema)["result"]
        folder=self.directory(delivery,segment,verdict["round"])
        path=folder/"expert/visual-review.json"
        report=json.loads(path.read_bytes())
        chosen=dict(report["visualReview"])
        if verdict["action"]=="保留全段交精剪":
            chosen.update(usableStart=0,usableEnd=float(versions[verdict["round"]]["duration"]))
        usable=verdict["action"]!="素材无法交片" and chosen["usableEnd"]>chosen["usableStart"]
        if usable:
            chosen.update(decision="采用并附剪点",cutAdvice=verdict["reason"])
            write_atomic(path,canonical(dict(report,visualReview=chosen,limitDecision=verdict)))
        with self.db() as db:
            if self._ended_in(db, delivery):
                db.execute(
                    "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=? AND state NOT IN ('已采用','已出片待选剪','已止损')",
                    (delivery, segment),
                )
                return
            db.execute("UPDATE job SET state=?,adopted=?,error=? WHERE delivery=? AND segment=? AND round=?",
                       ("已采用" if usable else "已止损",str(folder.relative_to(self.data)) if usable else None,
                        reason+" · "+verdict["reason"],delivery,segment,job["round"]))

    def finish(self, job, out, review, future):
        delivery, segment = job["delivery"], job["segment"]
        with self.db() as db:
            if self._ended_in(db, delivery):
                db.execute(
                    "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=? AND state NOT IN ('已采用','已出片待选剪','已止损')",
                    (delivery, segment),
                )
                return
            for suggestion in sorted(review.get("confirmedCarryForward", []), key=lambda d: d["slot"]):
                target = suggestion["target"]
                if (
                    target not in future
                    or not review["usableStart"]
                    <= suggestion["seconds"]
                    <= review["usableEnd"]
                ):
                    continue
                row = db.execute(
                    "SELECT deps FROM job JOIN adaptive USING(delivery,segment) WHERE delivery=? AND segment=? AND enabled=1 AND state='排队中' AND account IS NULL",
                    (delivery, target),
                ).fetchone()
                if not row:
                    continue
                deps = json.loads(row["deps"])
                if any(d["slot"] == suggestion["slot"] for d in deps):
                    continue
                dep = dict(
                    source=segment,
                    slot=suggestion["slot"],
                    note=suggestion["note"],
                    seconds=suggestion["seconds"],
                )
                # Validate the new position against all existing bindings; their sources may be different.
                order = {d["source"]: [] for d in deps}
                order.update({segment: [], target: future[target]["references"]})
                try:
                    route = db.execute("SELECT max_images FROM video_route WHERE delivery=?", (delivery,)).fetchone()
                    cap = route[0] if route else 9
                    revised = self.validate_deps(order, target, [*deps, dep], min(cap, future[target].get("maxImages", cap)))
                except ValueError:
                    continue
                db.execute(
                    "UPDATE job SET deps=? WHERE delivery=? AND segment=?",
                    (revised, delivery, target),
                )
            db.execute(
                "UPDATE job SET state='已采用',adopted=?,error='' WHERE delivery=? AND segment=?",
                (str(out.relative_to(self.data)), delivery, segment),
            )
        self.wake.set()

    def check_dispatch(self, delivery):
        from .expertrules import media_hold
        if media_hold(self.data, delivery):
            raise PollInterrupted()
        # A point read avoids taking the dispatcher's write lock while a model is starting.
        path = self.root / "queue.sqlite"
        if path.is_file():
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                cols = {r[1] for r in db.execute("PRAGMA table_info(episode_control)")}
                query = (
                    "SELECT 1 FROM episode_control WHERE delivery=? AND (paused=1 OR ended=1)"
                    if "ended" in cols
                    else "SELECT 1 FROM episode_control WHERE delivery=? AND paused=1"
                )
                if db.execute(query, (delivery,)).fetchone():
                    raise PollInterrupted()

    def execute(self, job, account, deps, sources):
        folder = self.directory(job["delivery"], job["segment"], job["round"])
        def report(label):
            self.check_dispatch(job["delivery"])
            production_steps.save_step(folder, label)
        with production_steps.observe(report):
            self._execute(job, account, deps, sources)

    def _video_received(self,job,out):
        delivery,segment=job['delivery'],job['segment']
        with self.db() as db:
            videobudget.mark(db,delivery,segment,job["round"],"success")
            if self._ended_in(db, delivery):
                db.execute(
                    "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=? AND state NOT IN ('已采用','已出片待选剪','已止损')",
                    (delivery, segment),
                )
                return False
            production_steps.save_step(out, "视频已取回，等待独立评审")
            db.execute("UPDATE job SET state='审片中' WHERE delivery=? AND segment=?", (delivery,segment))
        return True

    def _execute(self, job, account, deps, sources):
        delivery, segment = job["delivery"], job["segment"]
        out = self.directory(delivery, segment, job["round"])
        try:
            if job.get('receiveOnly'):
                videosegment.receive_existing(delivery,segment,out,account,self.stop_signal(delivery))
                self._video_received(job,out)
                return
            prepared, bindings = videosegment.prepare(
                self.data,
                delivery,
                segment,
                deps,
                sources,
                out,
                json.loads(job["changes"]),
            )
            if job["state"] == "生成中":
                # An in-flight task can still return its receipt during a director stop.
                if not (out/'trial.json').is_file():
                    self.check_dispatch(delivery)
                videosegment.generate(
                    self.data,
                    delivery,
                    segment,
                    out,
                    account,
                    workflow=job["workflow"],
                    prepared=prepared,
                    stop=self.stop_signal(delivery),
                    workbench_video=True,
                )
                if not self._video_received(job,out):
                    return
            from .expertrules import check_media_hold
            check_media_hold(self.data,delivery)
            with self.db() as db:
                budget = videobudget.limits(db, delivery)
            if budget and budget["counts"].get(segment, 0) >= 1 + videobudget.MAX_REWORKS_PER_SEGMENT:
                review = videosegment.release_video(self.data, delivery, segment, out)
                self.finish(job, out, review, self.future_refs(delivery, segment))
                return
            images, continuity = [], []
            for binding in bindings:
                folder = sources[binding["source"]]
                sheets = sorted(
                    (folder / "expert/work").glob("frames-*.jpg"),
                    key=lambda p: int(p.stem.split("-")[-1]),
                )
                if not sheets:
                    raise ValueError("缺少来源段已审画面")
                images.extend(sheets)
                continuity.append(dict(**binding, sheets=len(sheets)))
            future = self.future_refs(delivery, segment)
            review = videosegment.review(
                self.data, delivery, segment, out, continuity, images, future
            )["visualReview"]
            check_media_hold(self.data,delivery)
            if review["decision"] == "局部返工":
                changes = json.loads(job["changes"])
                next_round = job["round"] + 1
                with self.db() as db:
                    if self._ended_in(db, delivery):
                        db.execute(
                            "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=? AND state NOT IN ('已采用','已出片待选剪','已止损')",
                            (delivery, segment),
                        )
                        return
                    reason = (
                        "专家未给出可执行的局部修改"
                        if not review["localChange"].strip()
                        else videobudget.reserve(db, delivery, segment, next_round)
                    )
                    if not reason:
                        changes.append(review["localChange"])
                        db.execute(
                            "UPDATE job SET state='排队中',round=?,changes=?,account=NULL,error='' "
                            "WHERE delivery=? AND segment=?",
                            (
                                next_round,
                                json.dumps(changes, ensure_ascii=False),
                                delivery,
                                segment,
                            ),
                        )
                if reason:
                    self.decide_final_version(job,reason)
            else:
                self.finish(job, out, review, future)
        except videosegment.UploadRetryPending as exc:
            # No video request was sent. Reuse this round and its per-file receipts.
            with self.db() as db:
                videobudget.mark(db, delivery, segment, job["round"], "failed")
            self.defer_media(job, "排队中", exc)
        except MediaSubmissionUnknown as exc:
            self.update(job, "需处理", error=str(exc))
        except ManualFrameRetryError as exc:
            # Recheck the failed checkpoint on the next dispatch. A manual attempt
            # must not increase the automatic retry count or extend its backoff.
            self.update(job, "排队中", error="等待自动重试 · " + str(exc)[:300])
        except WriterRevisionError as exc:
            self.defer_media(job, "排队中", exc)
        except MediaCallError as exc:
            # A downloaded result can be reviewed again without another cloud submission.
            receipt=out/"trial.json"
            downloaded=receipt.is_file() and json.loads(receipt.read_bytes()).get("status")=="downloaded"
            self.defer_media(job,"审片中" if downloaded else "排队中",exc)
        except PollInterrupted:
            with self.db() as db:
                if self._ended_in(db, delivery):
                    db.execute(
                        "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=? AND state NOT IN ('已采用','已出片待选剪','已止损')",
                        (delivery, segment),
                    )
            return
        except videosegment.CloudCapacity:
            with self.db() as db:
                videobudget.mark(db,delivery,segment,job["round"],"failed")
                if self._ended_in(db, delivery):
                    db.execute(
                        "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=? AND state NOT IN ('已采用','已出片待选剪','已止损')",
                        (delivery, segment),
                    )
                    return
                if account.get("channel"):
                    db.execute("INSERT OR REPLACE INTO cooldown VALUES(?,?)", (account["name"], time.time() + 30))
                for a in db.execute(
                    "SELECT name FROM account WHERE name=? OR (pool<>'' AND pool=?)",
                    (account["name"], account["pool"]),
                ).fetchall():
                    db.execute(
                        "INSERT OR REPLACE INTO cooldown VALUES(?,?)",
                        (a["name"], time.time() + 30),
                    )
                db.execute(
                    "UPDATE job SET state='排队中',error='等待云端名额' WHERE delivery=? AND segment=?",
                    (delivery, segment),
                )
        except Exception as exc:
            receipt = out / "trial.json"
            failed = json.loads(receipt.read_bytes()) if receipt.exists() else {}
            status = failed.get("status")
            state = (
                "待核对" if status in ("submitting", "submitted", "query_error") else "需处理"
            )
            msg = str(exc)
            if account and account.get("key"):
                msg = msg.replace(account["key"], "[hidden]")
            # Resume a confirmed original task or review its existing file once.
            # Ambiguous submissions never get another submission.
            resume = (
                "审片中"
                if status == "downloaded"
                else "生成中"
                if status in ("submitted", "query_error")
                and json.loads(receipt.read_bytes()).get("task")
                else None
            )
            with self.db() as db:
                known_failure = status in ("rejected", "cloud_failed") or status is None or status in ("capacity","retry_ready")
                if known_failure:
                    videobudget.mark(db,delivery,segment,job["round"],"failed")
                if self._ended_in(db, delivery):
                    db.execute(
                        "UPDATE job SET state='已结束',error='导演已结束制作' WHERE delivery=? AND segment=? AND state NOT IN ('已采用','已出片待选剪','已止损')",
                        (delivery, segment),
                    )
                    return
                if status in VIDEO_STOP_STATES:
                    self._record_video_stop(db, job, status)
                    return
                if status == "cloud_failed" and not failed.get("parameterError") and not (out/"failed-submission.json").exists():
                    # A confirmed failure can retry this creative round once. Keep the cloud receipt.
                    videosegment.reset_failed(out)
                    state = "排队中"
                if (
                    resume
                    and db.execute(
                        "INSERT OR IGNORE INTO recovery VALUES(?,?,?,?)",
                        (delivery, segment, job["round"], resume),
                    ).rowcount
                ):
                    state = resume
                db.execute(
                    "UPDATE job SET state=?,error=? WHERE delivery=? AND segment=?",
                    (state, msg[:600], delivery, segment),
                )
        finally:
            self.wake.set()

    def retry(self, delivery, segment, *, resubmit_expert=False, resubmit=False, expected=None):
        with self.db() as db:
            if self._ended_in(db, delivery):
                raise ValueError("本集制作已结束，无法恢复原任务")
            row = db.execute(
                "SELECT * FROM job WHERE delivery=? AND segment=?", (delivery, segment)
            ).fetchone()
            if row and expected is not None and expected != _retry_token(row, self.directory(delivery, segment, row["round"])):
                return  # A delayed click refreshes the UI, never authorizes another attempt.
            if not row or row["state"] not in ("待核对", "需处理", "审片中", "已取消", "已超时"):
                raise ValueError("该段没有可恢复的任务")
            path = self.directory(delivery, segment, row["round"]) / "trial.json"
            r = json.loads(path.read_bytes()) if path.exists() else {}
            terminal = videosegment.video_query_status(r) in ("rejected", "cloud_failed", "cancelled")
            if expected is not None and terminal and not resubmit:
                return
            if resubmit and not terminal and not rejected_parameters(r):
                raise ValueError("本段状态已变化，请核对当前任务")
            expert = path.parent / "expert"
            resumed_state = None
            if resubmit_expert:
                if (r.get("status") != "downloaded" or not (expert / "independent-review.json").is_file()
                        or file_sha256(path.parent / "result.mp4") != r.get("sha256")):
                    raise ValueError("须保留已下载视频和原独审意见，才能只恢复专家确认")
                mediarequests.authorize_expert_retry(expert)
                db.execute("UPDATE media_retry SET until=0 WHERE delivery=? AND segment=? AND round=?",
                           (delivery, segment, row["round"]))
            elif row["state"] not in ("已取消", "已超时") and (
                mediarequests.pending_media(expert) or self._segment_pre_submit_pending(db, row, path.parent)
            ):
                resumed_state = self._authorize_segment_recovery(db, row, path.parent)
                if not resumed_state:
                    raise ValueError('原审片请求仍在处理中，请等待原请求结束')
                db.execute('UPDATE media_retry SET until=0 WHERE delivery=? AND segment=? AND round=?',
                           (delivery, segment, row['round']))
            if not r.get("task") and (r.get("status") in ("submitting", "submitted", "query_error", "timed_out")
                                      or (not r and not resumed_state and row["state"] in ("待核对", "已超时"))):
                raise ValueError("云端可能已接单，请先核对原任务号")
            if terminal:
                videosegment.reset_failed(path.parent, manual=resubmit)
                r = json.loads(path.read_bytes())
            elif resubmit and rejected_parameters(r):
                write_atomic(path, canonical(dict(r, manualResubmit=True)))
            elif not r and not resumed_state and row["round"] == 0 and row["state"] == "需处理":
                authorize_frame_retry(path.parent.parent)
            state = (
                resumed_state
                if resumed_state
                else "审片中"
                if r.get("status") == "downloaded"
                else "生成中"
                if r.get("task")
                else "排队中"
            )
            db.execute(
                "UPDATE job SET state=?,error='' WHERE delivery=? AND segment=?",
                (state, delivery, segment),
            )
            if state == "排队中":
                db.execute("UPDATE media_retry SET until=0 WHERE delivery=? AND segment=? AND round=? AND until>0",
                           (delivery, segment, row["round"]))
        self.wake.set()

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()

        def loop():
            self.root.mkdir(exist_ok=True, parents=True)
            with (self.root / "dispatch.lock").open("a") as lock:
                while not self.stop.is_set():
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.stop.wait(1)
                        continue
                    try:
                        self.dispatch()
                    except Exception:
                        logging.exception("视频任务派发失败")
                    self.wake.wait(2)
                    self.wake.clear()
                for t in self.running.values():
                    t.join()

        self.thread = threading.Thread(target=loop, daemon=True, name="h3-dispatch")
        self.thread.start()
