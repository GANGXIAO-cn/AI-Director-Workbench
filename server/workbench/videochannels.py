"""Persistent fal-compatible connections. Only non-secret settings leave the server."""
import json
import os
import re
import secrets
from urllib.parse import urlsplit

from .storage import canonical, sha256_bytes

SCHEMA = """
CREATE TABLE IF NOT EXISTS video_channel(id TEXT PRIMARY KEY,config TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS video_default(singleton INTEGER PRIMARY KEY CHECK(singleton=1),id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS video_assignment(delivery TEXT, segment TEXT, fp TEXT, pool TEXT, PRIMARY KEY(delivery,segment));
CREATE TABLE IF NOT EXISTS video_route(delivery TEXT PRIMARY KEY,channel TEXT NOT NULL,model TEXT NOT NULL,max_images INTEGER NOT NULL);
"""
H3 = dict(id="h3", name="RunningHub · H3", model="h3", format="h3", enabled=True,
          maxImages=9, maxSeconds=15, maxVideos=1, maxAudios=3, maxTotal=12,
          resolution="default", audio=True, aspects=["1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9", "21:9"])
FAL = dict(id="fal", name="fal.ai · HappyWan", model="alibaba/happy-wan/reference-to-video",
           format="happywan", protocol="fal-queue", site="https://queue.fal.run",
           uploadSite="https://rest.fal.ai", enabled=True, account="fal.ai", capacity=1,
           pool="", poolCapacity=1, maxImages=50, maxSeconds=45, maxVideos=10,
           maxAudios=10, maxTotal=70, resolution="1080p", audio=True,
           aspects=["adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"])


MODEL_LIMITS = frozenset(("maxSeconds", "maxImages", "maxVideos", "maxAudios", "maxTotal"))


def service_name(channel, model):
    """Use the frozen destination, independent of the template and current settings."""
    if channel == H3["id"]:
        return "H3"
    if channel == FAL["id"] or model == FAL["model"]:
        return "HappyWan"
    return model or "视频服务"


def receipt_service(receipt):
    binding = receipt.get("binding") or {}
    if binding.get("protocol") == "fal-queue" or binding.get("channel"):
        return service_name(binding.get("channel"), binding.get("model"))
    if binding.get("workflow") or "nodeInfoList" in receipt:
        return "H3"
    return "视频服务"


def connection_settings(config):
    return {k: v for k,v in config.items() if k not in MODEL_LIMITS}


def _connections(db):
    # Older account rows may contain overrides. Restore protocol limits in memory
    # without writing to the store or modifying already submitted requests.
    limits = {key: FAL[key] for key in MODEL_LIMITS}
    rows = {cid: {**json.loads(raw), **limits}
            for cid,raw in db.execute("SELECT id,config FROM video_channel")}
    return {"fal": FAL, **rows}


def _fingerprint(key):
    return sha256_bytes(key.encode())[:16]


def _env(fp):
    return "ADW_VIDEO_KEY_" + fp.upper()


def key_for(queue, channel, fp=None):
    fp = fp or channel.get("fingerprint")
    if fp:
        key = queue.credentials.get(_env(fp))
        if key and _fingerprint(key) == fp:
            return key
    if channel["id"] == "fal":
        key = queue.credentials.get("FAL_KEY") or os.getenv("FAL_KEY", "")
        if key and (not fp or _fingerprint(key) == fp):
            return key
    return ""


def catalog(queue):
    with queue.db() as db:
        rows = queue.account_profiles(db)
        entries = [dict(connection_settings(H3), connected=bool(rows and rows[0]["connected"]))]
        for config in _connections(db).values():
            public = connection_settings(config)
            public.pop("fingerprint", None)
            entries.append(dict(public, connected=bool(key_for(queue, config))))
        row = db.execute("SELECT id FROM video_default").fetchone()
        return dict(channels=entries, defaultId=row[0] if row else "h3")


def set_default(queue, cid):
    with queue.db() as db:
        if cid != "h3":
            config = _connections(db).get(cid)
            if not config or not config["enabled"] or not key_for(queue, config):
                raise ValueError("请先启用视频连接并配置账号")
        db.execute("INSERT OR REPLACE INTO video_default VALUES(1,?)", (cid,))
    return catalog(queue)


def _endpoint(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None or
            url.password is not None or url.query or url.fragment or "\\" in value or
            any(c.isspace() for c in value)):
        raise ValueError("服务地址须为 HTTPS，不能包含凭证、查询参数或片段")
    return value.rstrip("/")


def save(queue, values):
    cid = values.get("id") or "api-" + secrets.token_hex(6)
    if not isinstance(cid, str) or not re.fullmatch(r"fal|api-[a-z0-9-]{1,48}", cid):
        raise ValueError("视频通道编号无效")
    with queue.db() as db:
        old = _connections(db).get(cid)
        config = dict(connection_settings(old or FAL), id=cid)
        for k in ("name", "account", "pool", "model", "site", "uploadSite", "resolution", "protocol"):
            value = values.get(k, config[k])
            if not isinstance(value, str) or (k != "pool" and not value.strip()):
                raise ValueError("请填写连接、账号、地址和模型")
            config[k] = value.strip()
        if config["protocol"] != "fal-queue" or values.get("format", "happywan") != "happywan":
            raise ValueError("仅支持 fal 异步队列及 HappyWan 参考生视频参数")
        if not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)+", config["model"]) or ".." in config["model"]:
            raise ValueError("模型标识无效")
        for k in ("site", "uploadSite"):
            config[k] = _endpoint(config[k])
        if cid == "fal" and any(config[k] != FAL[k] for k in ("site", "uploadSite", "model")):
            raise ValueError("如需更换内置接口或模型，请新增自定义连接")
        for k in ("enabled", "audio"):
            config[k] = values.get(k, config[k])
            if type(config[k]) is not bool:
                raise ValueError("请核对启用状态及音轨开关")
        if config["resolution"] not in ("480p", "720p", "1080p"):
            raise ValueError("清晰度不支持")
        for k in ("capacity", "poolCapacity"):
            n = values.get(k, config[k])
            if type(n) is not int or n < 1:
                raise ValueError("账号和共享总并发须为正整数")
            config[k] = n
        key = values.get("key", "")
        if not isinstance(key, str) or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise ValueError("密钥格式无效")
        if cid != "fal" and (not old or any(old[k] != config[k] for k in ("site", "uploadSite"))) and not key:
            raise ValueError("新增或更改服务地址时请填写该服务专用的密钥")
        if key:
            fp = config["fingerprint"] = _fingerprint(key)
            queue.credentials.set(_env(fp), key)
        db.execute("INSERT OR REPLACE INTO video_channel VALUES(?,?)", (cid, canonical(config).decode()))
        if config["pool"]:
            db.execute("UPDATE video_channel SET config=json_set(config,'$.poolCapacity',?) "
                       "WHERE json_extract(config,'$.pool')=? AND id<>?", (config["poolCapacity"], config["pool"], cid))
    queue.wake.set()
    return catalog(queue)


def max_images(episode):
    profile = episode.get("videoProfile") or {}
    cap = FAL if profile.get("format") == "happywan" else H3
    route_limit = H3["maxImages"] if episode.get("videoChannel") == "h3" else cap["maxImages"]
    return min(route_limit, cap["maxImages"], profile.get("maxImages", cap["maxImages"]))


def bind(queue, db, delivery, episode):
    cid = episode.get("videoChannel") or "h3"
    channel = H3 if cid == "h3" else _connections(db).get(cid)
    if not channel or not channel["enabled"]:
        raise ValueError("本集视频连接不可用，请在视频与配乐通道中检查")
    # Validate real inputs, never infer the destination from the writing style.
    if episode.get("videoProfile"):
        kinds = {a["id"]:a["type"] for a in episode.get("assets",[])}
        for seg in episode.get("segments",[]):
            refs = seg["references"]
            seconds = seg["duration_s"]
            if seconds > channel["maxSeconds"] or (cid=="h3" and seconds < 5):
                raise ValueError(f'{seg["id"]} 需要 {seconds} 秒，{channel["name"]} 支持 {"5–" if cid=="h3" else "最多"}{channel["maxSeconds"]} 秒')
            for field,kind,title in [("maxImages","image","图片"),("maxVideos","video","视频"),
                                      ("maxAudios","audio","音频"),("maxTotal",None,"参考合计")]:
                count = sum(kinds[r["asset_id"]]==kind for r in refs) if kind else len(refs)
                if count > channel[field]:
                    raise ValueError(f'{seg["id"]} {title}需要 {count}，{channel["name"]} 上限 {channel[field]}')
    if cid != "h3" and not key_for(queue, channel):
        raise ValueError("本集视频连接缺少密钥")
    model = episode.get("videoModel") or channel["model"]
    if not isinstance(model, str) or ".." in model or not re.fullmatch(r"[A-Za-z0-9_./-]+", model):
        raise ValueError("视频模型标识无效")
    if cid == "fal" and model != FAL["model"]:
        raise ValueError("内置通道仅支持 HappyWan 参考生视频")
    limit = min(max_images(episode), channel["maxImages"])
    db.execute("INSERT OR IGNORE INTO video_route VALUES(?,?,?,?)", (delivery, cid, model, limit))
    return limit


def account(queue, db, route, saved=None, *, remember_key=True):
    config = _connections(db).get(route["channel"])
    if not config:
        raise ValueError("本集原视频连接不存在")
    original = saved and (saved.get("task") or saved.get("status") == "submitting")
    binding = saved["binding"] if original else {}
    if not original and not config["enabled"]:
        raise ValueError("本集视频连接已停用")
    key = key_for(queue, config, binding.get("keyFingerprint"))
    if not key:
        raise ValueError("本集原视频账号缺少密钥，请在视频与配乐通道中检查")
    fp = _fingerprint(key)
    if remember_key and not original and not config.get("fingerprint") and not queue.credentials.get(_env(fp)):
        # Preserve the first accepted environment key for later read-only recovery.
        queue.credentials.set(_env(fp), key)
    return dict(name="fal:" + config["id"], account=binding.get("account", config["account"]),
                site=binding.get("site", config["site"]), model=route["model"],
                fingerprint=fp, key=key, channel=config, capacity=config["capacity"],
                pool=config["pool"], pool_capacity=config["poolCapacity"])
