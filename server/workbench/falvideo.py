"""HappyWan reference-to-video via the fal queue and per-connection media storage."""
from datetime import datetime, timezone
from fractions import Fraction
import json
import math
import mimetypes
from pathlib import Path
import re
import subprocess
import time
from threading import Lock
from urllib.parse import urlsplit

import httpx

from .production_steps import step
from .storage import canonical, file_sha256, sha256_bytes, write_atomic
from .videochannels import FAL
from .videoformats import native_label

KINDS = {"image": "Image", "video": "Video", "audio": "Audio"}
# The elected dispatcher owns all video workers. Bound the lock table even for long series.
_UPLOAD_LOCKS = tuple(Lock() for _ in range(64))


def load(project, manifest, sid):
    """Read the immutable delivery without passing non-H3 inputs through H3 export."""
    root = project["root"].resolve()
    episode = project["data"]
    profile = episode["videoProfile"]
    source = next((s for s in episode["segments"] if s["id"] == sid), None)
    if not source:
        raise ValueError("交付中缺少本段")
    prompt_path = (root / source["prompt"]).resolve()
    if root not in prompt_path.parents or file_sha256(prompt_path) != manifest["files"][source["prompt"]]:
        raise ValueError("提示词与采用版本不同")
    by_id = {a["id"]: a for a in episode["assets"]}
    refs, assets, inputs = [], {}, {}
    counts = dict.fromkeys(KINDS, 0)
    for n, ref in enumerate(sorted(source["references"], key=lambda r: r["upload_order"]), 1):
        aid = ref["asset_id"]
        a = by_id[aid]
        kind = a["type"]
        if ref["upload_order"] != n or aid in assets or kind not in counts:
            raise ValueError("参考素材重复、类型无效或顺序不连续")
        path = (root / a["path"]).resolve()
        if a.get("fixed_role"):
            lock = project["snapshot"].get(a["fixed_role"])
            if not lock or lock["sha256"] != a["sha256"] or lock["version"] != a["version"] or Path(lock["path"]).resolve() != path:
                raise ValueError("固定角色与本集快照不一致")
        if root not in path.parents and not (a.get("fixed_role") and project["series"] in path.parents):
            raise ValueError("素材路径超出交付范围")
        raw = path.read_bytes()
        if not raw or sha256_bytes(raw) != a["sha256"]:
            raise ValueError("素材与采用版本不同")
        counts[kind] += 1
        label = ref["label"] if profile.get("format")=="h3" else f"{KINDS[kind]} {counts[kind]}"
        refs.append(dict(assetId=aid, label=label))
        assets[aid] = dict(id=aid, path=a["path"], name=path.name, kind=kind,
                           fixedRole=a.get("fixed_role") or a.get("category") in ("identity", "grid"),
                           sha256=a["sha256"])
        inputs[a["path"]] = raw
    settings = source.get("generation_settings") or {}
    params = dict(ratio=episode["aspect_ratio"], duration=source["duration_s"],
                  resolution=profile.get("resolution") or settings.get("resolution") or "1080p",
                  audio=settings.get("audio",profile.get("audio",True)))
    prompt = prompt_path.read_text(encoding="utf-8")
    return (dict(id=sid, prompt=prompt, params=params,
                 refs=refs, videoProfile=profile), assets, inputs)


def _duration(asset, raw):
    try:
        return _probe_duration(asset,raw)
    except (subprocess.SubprocessError, KeyError, ZeroDivisionError, OSError, json.JSONDecodeError) as exc:
        raise ValueError("参考文件无法读取，请核对文件格式及音视频轨道") from exc


def _probe_duration(asset, raw):
    kind = asset["kind"]
    if len(raw) > (100 if kind == "video" else 15) * 1_000_000:
        raise ValueError("参考视频不得超过 100 MB，参考音频不得超过 15 MB")
    if kind == "audio" and Path(asset["name"]).suffix.lower() not in (".wav", ".mp3"):
        raise ValueError("参考音频须为 WAV 或 MP3")
    # Provide a seekable descriptor so duration is reliable for MP4s with the index at the end.
    import tempfile
    with tempfile.TemporaryFile() as source:
        source.write(raw)
        source.seek(0)
        probe = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries", "format=duration,format_name:stream=codec_type,avg_frame_rate",
             "-of", "json", f"/dev/fd/{source.fileno()}"], pass_fds=(source.fileno(),), timeout=30, stderr=subprocess.PIPE))
    track = next((t for t in probe["streams"] if t["codec_type"] == kind), None)
    duration = float(probe["format"].get("duration") or 0)
    if not track or not 2 <= duration <= 45:
        raise ValueError("参考视频或音频须有相应轨道且每段为 2–45 秒")
    if kind == "video" and not 24 <= Fraction(track["avg_frame_rate"]) <= 60:
        raise ValueError("参考视频须为 24–60 帧/秒")
    if kind == "audio" and probe["format"]["format_name"] not in ("mp3", "wav"):
        raise ValueError("参考音频须为 WAV 或 MP3")
    return duration


def prompt_limit(channel, profile):
    # The official HappyWan endpoint counts the complete request, including references.
    limits = [spec["maxChars"] for spec in (profile, channel) if spec.get("maxChars")]
    if channel.get("model") == FAL["model"] and channel.get("site") == FAL["site"]:
        limits.append(25000)
    return min(limits, default=None)


def fit_prompt(prompt, limit, bindings, hashes):
    if not limit or len(prompt) <= limit:
        return prompt
    from .videoformats import compact_frame_declarations
    slots = [b["slot"] for b in bindings if 1 <= b["slot"] <= len(hashes)
             and b.get("imageHash") == hashes[b["slot"] - 1]]
    shorter = compact_frame_declarations(prompt, slots)
    if len(shorter) > limit:
        raise ValueError(f"实投提示词共 {len(prompt)} 字符，精简系统说明后仍有 {len(shorter)} 字符，"
                         f"字符上限 {limit}，超出 {len(shorter)-limit}。未删改创作内容，未提交视频。")
    return shorter


def compile_request(seg, assets, inputs, channel, *, bindings=()):
    profile, params = seg["videoProfile"], seg["params"]
    def limit(field):
        return min(FAL[field], channel[field], profile.get(field, FAL[field]))
    duration = params["duration"]
    if (type(duration) not in (int, float) or not math.isfinite(duration)
            or int(duration) != duration or not profile.get("minSeconds", 1) <= duration <= limit("maxSeconds")):
        raise ValueError("本段时长需为方案与接口支持的整数秒")
    if params["ratio"] not in channel["aspects"] or params["resolution"] not in ("480p", "720p", "1080p"):
        raise ValueError("所选视频接口不支持本集画幅或清晰度")
    if type(params["audio"]) is not bool:
        raise ValueError("请核对输出音轨设置")
    groups = {kind: [] for kind in KINDS}
    if len(seg["refs"]) > limit("maxTotal"):
        raise ValueError("参考素材总数超出本集或通道上限")
    for ref in seg["refs"]:
        asset = assets[ref["assetId"]]
        kind = asset["kind"]
        groups[kind].append(asset)
        if native_label(ref["label"]) != f"{KINDS[kind]} {len(groups[kind])}":
            raise ValueError("参考素材标签与实际投递顺序不一致")
    for kind, entries in groups.items():
        if len(entries) > limit("max" + KINDS[kind] + "s"):
            raise ValueError(f"{KINDS[kind]} 参考数超出本集或通道上限")
        if kind != "image":
            seconds=min(45,profile.get("max"+kind.title()+"Seconds",45))
            if sum(_duration(a,inputs[a["path"]]) for a in entries)>seconds:
                raise ValueError(f"参考视频或音频合计不能超过 {seconds} 秒")
    prompt = fit_prompt(seg["prompt"], prompt_limit(channel, profile), bindings,
                        [a["sha256"] for a in groups["image"]])
    if not prompt.strip():
        raise ValueError("缺少本轮实投正文")
    from .videoformats import media_labels
    if profile.get("format") == "h3":
        from .officialh3 import MEDIA, QUOTED_LITERAL
        labels = [("Image" if m[1]=="Picture" else m[1])+" "+m[2]
                  for m in MEDIA.finditer(QUOTED_LITERAL.sub("",prompt))]
    else:
        labels = media_labels(prompt)
    for label in labels:
        media,slot=label.split()
        if not 1 <= int(slot) <= len(groups[media.lower()]):
            raise ValueError(f"提示词引用了不存在的 {media} {slot}")
    return dict(prompt=prompt, duration=int(duration), resolution=params["resolution"],
                aspect_ratio=params["ratio"], audio=params["audio"]), groups


def _address(url, origin=None):
    if not isinstance(url, str):
        raise ValueError("视频服务没有返回有效地址")
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.fragment or "\\" in url or
            (origin and (parts.netloc != urlsplit(origin).netloc or parts.query))):
        raise ValueError("服务返回的地址与原连接不符")
    return url


def _failure_info(payload, status, key):
    """Keep the useful validation fields, never the echoed input or full response."""
    data = payload if isinstance(payload, dict) else {}
    detail = data.get("detail") or data.get("error") or data.get("message")
    rows = detail if isinstance(detail, list) else [detail]
    messages = []
    invalid_types = ("string_too_long", "validation_error", "invalid_request_error")
    invalid = status in (400, 422) or data.get("error_type") in invalid_types
    for row in rows[:3]:
        if isinstance(row, str):
            row = {"msg": row}
        if not isinstance(row, dict):
            continue
        kind = str(row.get("type") or data.get("error_type") or "")
        loc = row.get("loc")
        field = ".".join(map(str, loc)) if isinstance(loc, list) else ""
        msg = row.get("msg") or row.get("message") or ""
        if not isinstance(msg, str):
            msg = ""
        echo = row.get("input")
        if isinstance(echo, str) and echo:
            msg = msg.replace(echo, "[输入内容]")
        if kind in invalid_types or field.startswith("body."):
            invalid = True
        if kind == "string_too_long" and field == "body.prompt":
            msg = "实投提示词超过平台字符上限。" + msg
        value = " ".join(filter(None, [field, kind, msg]))
        if key:
            value = value.replace(key, "[hidden]")
        value = re.sub(r"https?://\S+", "[链接]", value)
        if value:
            messages.append(value[:240])
    prefix = f"HTTP {status} " if status >= 400 else ""
    return dict(parameterError=invalid, message=prefix + ("；".join(messages) or "平台未提供具体原因"))


def _failure_response(response, key):
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    return _failure_info(payload, response.status_code, key)


class FalQueue:
    protocol = "fal-queue"

    def __init__(self, client, key, state):
        self.client = client
        self.headers = {"Authorization": "Key " + key}
        self.state = state
        self._cdn_auth = None
        self._cdn_lock = Lock()

    def _upload_authorization(self):
        # Scope the short-lived credential to this connection, never to the on-disk receipt.
        with self._cdn_lock:
            if self._cdn_auth and self._cdn_auth[0] > datetime.now(timezone.utc):
                return self._cdn_auth[1]
            response = self.client.post(FAL["uploadSite"] + "/storage/auth/token",
                                        params={"storage_type":"fal-cdn-v3"}, headers=self.headers, json={})
            response.raise_for_status()
            try:
                info = response.json()
                expiry = datetime.fromisoformat(info["expires_at"].replace("Z","+00:00"))
                scheme, token = info["token_type"], info["token"]
                if (expiry.tzinfo is None or expiry <= datetime.now(timezone.utc)
                        or not all(isinstance(s,str) and s.isascii() and s.isprintable() and s.strip()
                                   for s in (scheme,token))):
                    raise ValueError
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ValueError("fal 上传授权无效或已过期") from None
            self._cdn_auth = expiry, f"{scheme} {token}"
            return self._cdn_auth[1]

    def _upload_v3(self, name, content_type, data):
        headers = {"Authorization":self._upload_authorization(), "Content-Type":content_type}
        # The filename is optional. Non-ASCII delivery names cannot be HTTP header values.
        if name and name.isascii() and name.isprintable():
            headers["X-Fal-File-Name"] = name
        response = self.client.post("https://v3.fal.media/files/upload", headers=headers, content=data)
        response.raise_for_status()
        try:
            url = response.json()["access_url"]
        except (ValueError, KeyError, TypeError):
            raise ValueError("fal 未返回已上传素材的访问地址") from None
        return _address(url)

    def upload(self, config, asset, data, folder):
        digest = sha256_bytes(data)
        if digest != asset["sha256"]:
            raise ValueError("本轮参考内容已变动")
        identity = [config["id"], config["uploadSite"], self.state["binding"]["keyFingerprint"], digest]
        path = folder / (sha256_bytes(canonical(identity)) + ".json")
        with _UPLOAD_LOCKS[int(digest[:2], 16) % len(_UPLOAD_LOCKS)]:
            return self._upload_or_reuse(config, asset, data, path)

    def _upload_or_reuse(self, config, asset, data, path):
        if path.is_file():
            cached = json.loads(path.read_bytes())
            url = _address(cached["url"])
            response = self.client.head(url)
            if response.is_success:
                return url
            if response.status_code == 405:
                with self.client.stream("GET", url, headers={"Range": "bytes=0-0"}) as response:
                    if response.is_success:
                        return url
            if response.status_code not in (403, 404, 410):
                response.raise_for_status()
        content_type = mimetypes.guess_type(asset["name"])[0] or "application/octet-stream"
        if config["uploadSite"] == FAL["uploadSite"]:
            url = self._upload_v3(Path(asset["name"]).name, content_type, data)
        else:
            url = self._upload_compatible(config, asset, content_type, data)
        write_atomic(path, canonical({"url": url}))
        return url

    def _upload_compatible(self, config, asset, content_type, data):
        init = self.client.post(config["uploadSite"] + "/storage/upload/initiate?storage_type=gcs",
                                headers=self.headers,
                                json=dict(file_name=Path(asset["name"]).name, content_type=content_type))
        init.raise_for_status()
        info = init.json()
        self.client.put(_address(info["upload_url"]), content=data,
                        headers={"Content-Type": content_type}).raise_for_status()
        return _address(info["file_url"])

    def query(self, task, timeout=120):
        site = self.state["binding"]["site"]
        def get(url):
            return self.client.get(_address(url, site), headers=self.headers, timeout=min(timeout, 120))
        status = get(self.state["statusUrl"])
        status.raise_for_status()
        data = status.json()
        phase = data.get("status")
        key = self.headers["Authorization"].removeprefix("Key ")
        if phase == "FAILED":
            return dict(code=phase, **_failure_info(data, status.status_code, key))
        if phase in ("IN_QUEUE", "IN_PROGRESS", "CANCELLED"):
            return {"code": phase}
        if phase != "COMPLETED":
            raise ValueError("视频队列未返回有效进度，请继续查询原任务")
        result = get(self.state["responseUrl"])
        if result.status_code in (202, 409):
            return {"code": "RESULT_PENDING"}
        if result.status_code in (400, 422) or data.get("error"):
            info = (_failure_response(result, key) if result.status_code in (400, 422)
                    else _failure_info(data, status.status_code, key))
            return dict(code="FAILED", **info)
        result.raise_for_status()
        url = _address((result.json().get("video") or {}).get("url"))
        return {"code": 0, "data": [dict(nodeId="video", fileType="mp4", fileUrl=url)]}


def generate(data, delivery, segment, out, account, prepared, stop, submit):
    from .videosegment import CloudCapacity, UploadRetryPending, _receive_submitted
    config = account["channel"]
    seg, assets, inputs = prepared
    receipt = out / "trial.json"
    saved = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
    if saved.get("task"):
        from .videosegment import receive_existing
        return receive_existing(delivery, segment, out, account, stop)
    if saved and saved.get("status") not in ("retry_ready", "uploading", "capacity"):
        raise ValueError("此前提交尚待核对，不会自动重提")
    ledger = out / "bindings.json"
    frames = json.loads(ledger.read_bytes()).get("bindings", []) if ledger.is_file() else []
    body, groups = compile_request(seg, assets, inputs, dict(config, model=account["model"], site=account["site"]),
                                   bindings=frames)
    binding = dict(protocol="fal-queue", site=account["site"], channel=config["id"],
                   account=account["account"], model=account["model"], keyFingerprint=account["fingerprint"],
                   delivery=delivery, segment=segment, inputHash=sha256_bytes(canonical([seg, assets])))
    if saved and saved["binding"]["inputHash"] != binding["inputHash"]:
        raise ValueError("本轮原稿或参考已变，请先核对原任务")
    # A director can explicitly resubmit a rejected request. Automatic recovery
    # retains the parameter guard. The new upload receipt consumes the grant.
    if (saved.get("parameterError") and not saved.get("manualResubmit") and saved.get("prompt") == body["prompt"]
            and all(saved["binding"].get(k) == binding[k] for k in ("site", "model"))):
        raise ValueError("视频参数未改变，未重复提交。" + saved.get("message", "请先修正原错误"))
    if not submit:
        return
    state = dict(binding=binding, prompt=body["prompt"], params={k:v for k,v in body.items() if k != "prompt"},
                 references={k:[a["sha256"] for a in entries] for k,entries in groups.items()}, status="uploading")
    def save():
        write_atomic(receipt, canonical(state))
    save()
    with httpx.Client(timeout=120) as client:
        hub = FalQueue(client, account["key"], state)
        uploads = Path(data) / "video-production" / ".fal-media"
        urls = {}
        for kind, entries in groups.items():
            if not entries:
                continue
            ordered = []
            for asset in entries:
                step("正在核对并上传视频参考素材")
                digest = asset["sha256"]
                if digest not in urls:
                    try:
                        urls[digest] = hub.upload(config, asset, inputs[asset["path"]], uploads)
                    except httpx.HTTPStatusError as exc:
                        code = exc.response.status_code
                        if code in (408, 425, 429) or 500 <= code < 600:
                            raise UploadRetryPending(f"素材上传暂不可用（HTTP {code}），保留已上传素材") from None
                        raise ValueError(f"素材上传失败（HTTP {code}）") from None
                    except httpx.TransportError:
                        raise UploadRetryPending("参考素材上传连接超时或中断，保留已上传素材") from None
                ordered.append(urls[digest])
            body[f"reference_{kind}_urls"] = ordered
        step("正在向视频通道提交，本轮接单待确认")
        state["status"] = "submitting"
        save()
        try:
            response = client.post(account["site"] + "/" + account["model"], headers=hub.headers, json=body)
        except httpx.TransportError:
            raise ValueError("提交后未确认接单，请先核对原任务") from None
        if response.status_code == 429:
            state["status"] = "capacity"
            save()
            raise CloudCapacity("视频通道名额已满")
        if response.status_code in (400, 401, 402, 403, 404, 422):
            state.update(status="rejected", code=response.status_code, **_failure_response(response, account["key"]))
            save()
            raise ValueError("视频服务拒绝提交：" + state["message"])
        if not response.is_success:
            raise ValueError("提交后尚未确认接单，请先核对原任务")
        reply = response.json()
        task = reply.get("request_id")
        if not isinstance(task, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task):
            raise ValueError("未返回任务号，请先核对原任务")
        prefix = "/".join(account["model"].split("/")[:2])
        base = f"{account['site']}/{prefix}/requests/{task}"
        state.update(status="submitted", task=task, submittedAt=time.time(),
                     statusUrl=base + "/status", responseUrl=base)
        save()
        for key, field in (("statusUrl", "status_url"), ("responseUrl", "response_url")):
            if reply.get(field):
                state[key] = _address(reply[field], account["site"])
        save()
        return _receive_submitted(hub, account["key"], out, state, stop, workbench_video=True)
