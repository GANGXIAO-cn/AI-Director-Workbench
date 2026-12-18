"""Native Gemini requests shared by workbench, film and image entry points."""
import base64
import fcntl
import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import gemini_billing as billing
from .db import connect
from .errors import Rejected
from .executors.base import TEXT_FORMATS, text_result, ExecOutcome
from .providers import client_options
from .storage import canonical, write_atomic


class GeminiError(Exception):
    def __init__(self, kind, message):
        self.kind = kind
        super().__init__(message)


def checked(response):
    if response.status_code != 200:
        code = response.status_code
        kind = {401: "authentication", 403: "authentication", 429: "quota", 404: "unavailable"}.get(code, "network")
        raise GeminiError(kind, f"Gemini 返回 HTTP {code}，请核对连接、型号、输入和配额")
    return response.json()


INLINE_BUDGET = 18_000_000


def video_part(client, cfg, headers, path, cache, timeout, available):
    if 4 * ((path.stat().st_size + 2) // 3) < available:
        return inline_part(path, "video/mp4")
    base = cfg["base_url"]
    signature = hashlib.sha256(f"{cfg['binding']}:{path}:{path.stat().st_mtime_ns}:{path.stat().st_size}".encode()).hexdigest()
    cache = cache / ("file-" + signature + ".json")
    info = json.loads(cache.read_bytes()) if cache.is_file() else None
    if info:
        probe = client.get(base + "/" + info["name"], headers=headers)
        info = None if probe.status_code == 404 else checked(probe)
    if not info:
        endpoint = base.rsplit("/", 1)
        upload = client.post(endpoint[0] + "/upload/" + endpoint[1] + "/files",
                             headers={**headers, "X-Goog-Upload-Protocol": "resumable",
                                      "X-Goog-Upload-Command": "start", "X-Goog-Upload-Header-Content-Type": "video/mp4",
                                      "X-Goog-Upload-Header-Content-Length": str(path.stat().st_size)},
                             json={"file": {"display_name": path.name}})
        url = upload.headers.get("x-goog-upload-url", "")
        if upload.status_code != 200 or urlsplit(url)[:2] != urlsplit(base)[:2]:
            raise GeminiError("network", "所选连接未返回有效的视频上传地址")
        with path.open("rb") as stream:
            info = checked(client.post(url, content=stream, headers={"Content-Type": "video/mp4",
                         "Content-Length": str(path.stat().st_size), "X-Goog-Upload-Command": "upload, finalize",
                         "X-Goog-Upload-Offset": "0"}))["file"]
        if not re.fullmatch(r"files/[a-zA-Z0-9_-]+", info["name"]):
            raise GeminiError("network", "上传回执无效")
        write_atomic(cache, canonical({"name": info["name"]}))
    deadline = time.monotonic() + timeout
    while info.get("state") == "PROCESSING" and time.monotonic() < deadline:
        time.sleep(2)
        info = checked(client.get(base + "/" + info["name"], headers=headers))
    if info.get("state") != "ACTIVE":
        raise GeminiError("unavailable", "视频文件尚未就绪，请按原分段恢复")
    return {"fileData": {"mimeType": "video/mp4", "fileUri": info["uri"]}}


def inline_part(path, mime=None):
    if not mime:
        from PIL import Image
        with Image.open(path) as img:
            mime = img.get_format_mimetype() or "image/png"
    return {"inlineData": {"mimeType": mime, "data": base64.b64encode(path.read_bytes()).decode("ascii")}}


def generate(db_path, config, key, model, prompt, images, videos, generation, marker, timeout, receipt, transport=None):
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise GeminiError("submission_unknown", "原请求仍在执行")
        return _generate(db_path, config, key, model, prompt, images, videos, generation, marker, timeout, receipt, transport)


def _generate(db_path, config, key, model, prompt, images, videos, generation, marker, timeout, receipt, transport):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", model or ""):
        raise GeminiError("unavailable", "Gemini 型号无效")
    if marker.is_file() and json.loads(marker.read_bytes()).get("state") == "submitted":
        raise GeminiError("submission_unknown", "原请求已发出，结果待核对")
    url = config["base_url"] + "/models/" + model
    headers = {"x-goog-api-key": key} if key else {}
    provider = config["id"]
    ident = str(uuid.uuid4())
    receipt.update(provider="api:" + provider, model=model, protocol="gemini", binding=config["binding"],
                   proxy=config["proxy"], clientRequestId=ident, startedAt=time.time(), streaming=False)
    sent = reserved = False
    image = "IMAGE" in generation.get("responseModalities", [])
    receipt["image"] = image
    try:
        with httpx.Client(**client_options(config["proxy"]), timeout=timeout, transport=transport) as client:
            parts = [{"text": prompt}, *(inline_part(Path(img)) for img in images)]
            available = INLINE_BUDGET - len(prompt.encode()) - sum(len(p["inlineData"]["data"]) for p in parts if "inlineData" in p)
            for video in videos:
                part = video_part(client, config, headers, Path(video), db_path.parent / "gemini-file-cache", timeout, available)
                parts.append(part)
                if "inlineData" in part:
                    available -= len(part["inlineData"]["data"])
            contents = [{"role": "user", "parts": parts}]
            with connect(db_path) as db:
                policy = billing.policy(db, provider, model)
            total = None
            if policy["limited"]:
                total = checked(client.post(url + ":countTokens", headers=headers, json={"contents": contents}))["totalTokens"]
                generation["maxOutputTokens"] = policy["maxOutput"]
            payload = {"contents": contents, "generationConfig": generation}
            if receipt.get("purpose") == "topic_search":
                payload["tools"] = [{"google_search":{}}]
            receipt["reservedMicros"] = billing.reserve(db_path, provider, model, ident, total, image, policy["maxOutput"], marker,
                tier=generation.get("imageConfig", {}).get("imageSize", "1K"), expected_policy=policy)
            reserved = True
            receipt["state"] = "submitted"
            write_atomic(marker, canonical(receipt))
            sent = True
            response = client.post(url + ":generateContent", headers=headers, json=payload)
            receipt["status"] = response.status_code
            if response.status_code >= 500 or response.status_code == 202:
                raise GeminiError("submission_unknown", f"Gemini 返回 HTTP {response.status_code}，结果待核对")
            receipt["state"] = "returned"
            if response.status_code != 200:
                billing.settle(db_path, ident, not_sent=True)
            body = checked(response)
            usage = body.get("usageMetadata")
            receipt["usageMetadata"] = usage
            receipt["responseId"] = body.get("responseId")
            write_atomic(marker, canonical(receipt))
            billing.settle(db_path, ident, usage, image=image)
            receipt.update(responseId=body.get("responseId"), reportedModel=body.get("modelVersion"), usageMetadata=usage)
            if isinstance(usage, dict) and "candidatesTokenCount" in usage and "promptTokenCount" in usage:
                thoughts = usage.get("thoughtsTokenCount", 0)
                receipt["usage"] = dict(prompt_tokens=usage["promptTokenCount"], completion_tokens=usage["candidatesTokenCount"] + thoughts,
                                        completion_tokens_details={"reasoning_tokens": thoughts},
                                        prompt_tokens_details={"cached_tokens": usage.get("cachedContentTokenCount", 0)})
            candidates = body.get("candidates") or []
            if not candidates:
                raise GeminiError("empty_response", "Gemini 未返回候选结果")
            candidate = candidates[0]
            if candidate.get("finishReason", "STOP") != "STOP":
                raise GeminiError("truncated_response", "Gemini 未返回完整结果：" + str(candidate.get("finishReason")))
            if receipt.get("purpose") == "topic_search":
                return candidate
            return [p for p in candidate["content"]["parts"] if not p.get("thought")]
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        if reserved:
            billing.settle(db_path, ident, not_sent=True)
        receipt["state"] = "not_sent"
        raise GeminiError("network", "未能连接 Gemini") from exc
    except httpx.TransportError as exc:
        raise GeminiError("submission_unknown" if sent else "network", "Gemini 连接中断") from exc
    except Rejected as exc:
        raise GeminiError("quota", str(exc)) from exc
    finally:
        if reserved:
            billing.settle(db_path, ident, receipt.get("usageMetadata"), not_sent=not sent, image=image)
        receipt.setdefault("state", "not_sent")
        receipt["totalMs"] = round((time.time() - receipt["startedAt"]) * 1000)
        write_atomic(marker, canonical(receipt))


def execute(db_path, config, key, request):
    gen = {}
    prompt = request.prompt
    if request.schema:
        gen["responseMimeType"] = "application/json"
        prompt += "\nReturn one JSON object matching this schema:\n" + json.dumps(request.schema, ensure_ascii=False)
    model, effort = request.model, request.effort
    if effort and model in ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite"):
        gen["thinkingConfig"] = {"thinkingBudget": {"low": 1024, "medium": 4096, "high": 8192,
                                                   "xhigh": 16384, "max": -1}.get(effort, -1)}
    elif effort and model in ("gemini-3-flash-preview", "gemini-3-pro-preview", "gemini-3.1-pro-preview",
                              "gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.6-flash",
                              "gemini-3.8-flash", "gemini-4-carbon", "gemini-4-argon", "gemini-4-neon", "gemini-4-hydrogen"):
        level = {"low":"LOW", "medium":"MEDIUM"}.get(effort, "HIGH")
        if model == "gemini-3-pro-preview" and level == "MEDIUM":
            level = "HIGH"
        if model in ("gemini-4-neon","gemini-4-hydrogen") and effort in ("xhigh","max"):
            level = "XHIGH"
        gen["thinkingConfig"] = {"thinkingLevel":level}
    receipt = dict(runId=request.run_id, attempt=request.attempt, replyFormat=request.reply_format, purpose=request.purpose, kind=request.kind)
    try:
        parts = generate(db_path, config, key, request.model, prompt, request.images, request.videos, gen,
                         request.workdir / f"api-dispatch-{request.attempt}.json", request.timeout, receipt)
        raw = "".join(p.get("text", "") for p in parts)
        write_atomic(request.workdir.parent / f"raw-response-{request.attempt}.txt", raw.encode())
        if request.reply_format in TEXT_FORMATS:
            return text_result(raw, reported_model=receipt.get("reportedModel"))
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("expected object")
        return ExecOutcome(True, structured=result, reported_model=receipt.get("reportedModel"))
    except GeminiError as exc:
        return ExecOutcome(False, error_class=exc.kind, diagnostic=str(exc))
    except (ValueError, IndexError, KeyError, OSError, TypeError):
        return ExecOutcome(False, error_class="schema", diagnostic="Gemini 输入或回包格式无效")
