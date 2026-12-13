"""A selected OpenAI-compatible chat endpoint, with one fresh conversation per call."""
import base64
import json
import mimetypes
from pathlib import Path
from time import monotonic, time
from uuid import uuid4

import httpx

from .base import TEXT_FORMATS, text_result, Executor, ExecOutcome
from .cli import redact
from ..storage import canonical, write_atomic
from ..db import connect
from ..providers import OPENAI_BASE, client_options, provider_key, validate_address


UNKNOWN_REPLY = "请求已经发出，结果待核对。请沿原连接查看原任务。"
TIMEOUT_PHASES = {
    httpx.PoolTimeout: "connection_pool",
    httpx.ConnectTimeout: "connect",
    httpx.WriteTimeout: "send_request",
}


def unresolved_dispatch(directory):
    for path in directory.rglob("api-dispatch-*.json"):
        receipt = json.loads(path.read_bytes())
        if receipt.get("state") == "submitted":
            return receipt
    return None


def stream_events(response):
    """SSE records can span network packets or contain multiple data lines."""
    data = []
    for line in response.iter_lines():
        if not line:
            if data:
                yield "\n".join(data)
                data = []
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
    if data:
        yield "\n".join(data)


def record_usage(receipt, body):
    """Keep reported counts only; missing reasoning/cache counts are not zero."""
    usage = body.get("usage")
    if isinstance(usage, dict):
        saved = receipt.setdefault("usage", {})
        for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(name)
            if type(value) is int and value >= 0:
                saved[name] = value
        for name, fields in (
            ("prompt_tokens_details", ("cached_tokens", "cache_write_tokens", "audio_tokens")),
            ("completion_tokens_details", ("reasoning_tokens", "audio_tokens",
                                           "accepted_prediction_tokens", "rejected_prediction_tokens")),
        ):
            details = usage.get(name)
            if isinstance(details, dict):
                counts = {key: details[key] for key in fields
                          if type(details.get(key)) is int and details[key] >= 0}
                if counts:
                    saved.setdefault(name, {}).update(counts)
    if isinstance(body.get("service_tier"), str):
        receipt["serviceTier"] = redact(body["service_tier"], 80)
    if isinstance(body.get("model"), str):
        receipt["reportedModel"] = redact(body["model"], 256)


def read_chat_stream(response, request, receipt, marker, started):
    """Persist received text, never adopt an unfinished stream as a complete answer."""
    parts, finish, done, model = [], None, False, None
    last_saved = started
    raw_path = request.workdir.parent / f"raw-response-{request.attempt}.txt"
    with raw_path.open("w", encoding="utf-8") as raw:
        try:
            for data in stream_events(response):
                now = monotonic()
                first = "firstEventMs" not in receipt
                receipt.setdefault("firstEventMs", round((now - started) * 1000))
                receipt["lastEventMs"] = round((now - started) * 1000)
                if data.strip() == "[DONE]":
                    done = True
                    break
                event = json.loads(data)
                if event.get("error"):
                    raise httpx.RemoteProtocolError("API stream returned an error event")
                if isinstance(event.get("id"), str):
                    receipt["responseId"] = redact(event["id"], 256)
                model = event.get("model") or model
                record_usage(receipt, event)
                for choice in event.get("choices", []):
                    if choice.get("index", 0) != 0:
                        continue
                    content = choice.get("delta", {}).get("content")
                    if isinstance(content, str) and content:
                        first = first or "firstTextMs" not in receipt
                        receipt.setdefault("firstTextMs", round((now - started) * 1000))
                        receipt["lastTextMs"] = round((now - started) * 1000)
                        parts.append(content)
                        raw.write(content)
                        receipt["outputChars"] = receipt.get("outputChars", 0) + len(content)
                    if choice.get("finish_reason") is not None:
                        finish = choice["finish_reason"]
                        receipt["finishReason"] = finish
                        first = True
                if first or now - last_saved >= 2:
                    raw.flush()
                    write_atomic(marker, canonical(receipt))
                    last_saved = now
        except httpx.TransportError as error:
            if finish is None:
                raise
            # The model already finished. A lost usage/[DONE] tail must not discard its answer.
            receipt["streamTailError"] = type(error).__name__
        finally:
            raw.flush()
            write_atomic(marker, canonical(receipt))
    if not done and finish is None:
        raise httpx.RemoteProtocolError("API stream ended before completion")
    receipt["streamComplete"] = True
    return dict(model=model, choices=[dict(message=dict(content="".join(parts)), finish_reason=finish)])


class ChatAPIExecutor(Executor):
    isolation = "session"
    reads_blob_bytes = True
    reads_images = True
    strict_schema = False
    union_schema = False

    def __init__(self, db_path, provider_id, keys):
        self.db_path = db_path
        self.provider_id = provider_id
        self.name = "api:" + provider_id
        self.keys = keys

    def config(self):
        with connect(self.db_path) as db:
            return dict(db.execute("SELECT * FROM api_provider WHERE id=?", (self.provider_id,)).fetchone())

    def _profile(self, config, model):
        from ..modeltypes import profile
        from ..providers import model_metadata
        labels = json.loads(config["labels"]).get(model, [])
        with connect(self.db_path) as db:
            metadata = model_metadata(db, config["binding"]).get(model)
        return profile(model, labels, metadata)

    def supports_video(self, model):
        config = self.config()
        capabilities = self._profile(config, model)
        uses = capabilities["uses"]
        return config["base_url"] != OPENAI_BASE and capabilities["role"] and (
            "video" in uses or (capabilities["manual"] and not uses and config["protocol"] == "gemini"))

    def supports_audio(self, model):
        config = self.config()
        return (model == "gpt-6.3-astra" and config["protocol"] != "gemini"
                and config["base_url"].rstrip("/") == OPENAI_BASE)

    def supports_images(self, model):
        capabilities = self._profile(self.config(), model)
        return capabilities["role"] and ("vision" in capabilities["uses"] or
                                         (capabilities["manual"] and not capabilities["uses"]))

    def probe(self):
        config = self.config()
        authenticated = config["auth"] == "local" or bool(self.key(config))
        return dict(provider=self.name, status="configured", authenticated=None if authenticated else False)

    def key(self, config):
        return provider_key(config, self.keys)

    def start(self, request):
        config = self.config()
        if request.connection.get("binding", config["binding"]) != config["binding"]:
            return ExecOutcome(False, error_class="unavailable", diagnostic="服务地址已变化，请重新选择当前连接")
        key = self.key(config) if config["auth"] == "bearer" else None
        if config["auth"] == "bearer" and not key:
            return ExecOutcome(False, error_class="authentication", diagnostic="所选 API 尚未配置凭证")
        if not request.model:
            return ExecOutcome(False, error_class="unavailable", diagnostic="请指定 API 型号")
        capabilities = self._profile(config, request.model)
        if not capabilities["role"]:
            return ExecOutcome(False, error_class="unavailable", diagnostic=f"所选型号用于{capabilities['kind']}，请选择对话型号")
        if request.effort and not capabilities["manual"] and request.effort not in capabilities["levels"]:
            from dataclasses import replace
            request = replace(request, effort=None)
        if request.images and not self.supports_images(request.model):
            return ExecOutcome(False, error_class="unavailable", diagnostic="所选 API 型号未标注识图能力")
        if request.videos and not self.supports_video(request.model):
            return ExecOutcome(False, error_class="unavailable", diagnostic="所选型号未配置 MP4 视频理解能力")
        if request.audio_url and not self.supports_audio(request.model):
            return ExecOutcome(False, error_class="unavailable", diagnostic="当前通道不支持配乐试听")
        if config["protocol"] == "gemini":
            from ..gemini import execute
            return execute(self.db_path, config, key, request)
        prompt = request.prompt
        if request.schema:
            prompt += "\nReturn one JSON object matching this schema:\n" + json.dumps(request.schema, ensure_ascii=False)
        content = prompt
        if request.images or request.videos or request.audio_url:
            content = [{"type": "text", "text": prompt}]
            if request.audio_url:
                content.append(dict(type="input_audio", audio_url=request.audio_url))
            for path in map(Path, request.images):
                raw = path.read_bytes()
                mime = mimetypes.guess_type(path.name)[0]
                if not mime:
                    from io import BytesIO
                    from PIL import Image
                    with Image.open(BytesIO(raw)) as image:
                        mime = image.get_format_mimetype() or "image/png"
                encoded = base64.b64encode(raw).decode("ascii")
                content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
            for path in map(Path, request.videos):
                encoded = base64.b64encode(path.read_bytes()).decode("ascii")
                content.append({"type": "video_url", "video_url": {"url": "data:video/mp4;base64," + encoded}})
        # Official text tasks use durable background responses, regardless of stage.
        # Compatible providers retain their existing Chat Completions protocol.
        if config["base_url"].rstrip("/") == OPENAI_BASE:
            from .responses_api import start_background
            return start_background(request, config, key, content)
        payload = dict(model=request.model, messages=[dict(role="user", content=content)],
                       stream=False)
        if request.effort:
            payload["reasoning_effort"] = request.effort
        url = validate_address(config["base_url"], config["auth"]) + "/chat/completions"
        marker = request.workdir / f"api-dispatch-{request.attempt}.json"
        if marker.is_file() and json.loads(marker.read_bytes()).get("state") == "submitted":
            return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)
        client_request_id = str(uuid4())
        headers = {"X-Client-Request-Id": client_request_id}
        if key:
            headers["Authorization"] = "Bearer " + key
        receipt = dict(provider=self.name, model=request.model, binding=config["binding"],
                       protocol=config["protocol"], proxy=config["proxy"], state="submitted", clientRequestId=client_request_id, streaming=False,
                       startedAt=time(), effort=request.effort,
                       replyFormat=request.reply_format, purpose=request.purpose, kind=request.kind, runId=request.run_id, attempt=request.attempt)
        write_atomic(marker, canonical(receipt))
        started = monotonic()
        read_phase = "response_headers"
        try:
            with httpx.Client(**client_options(config["proxy"]), timeout=request.timeout) as client:
                with client.stream("POST", url, headers=headers, json=payload) as response:
                    headers_ms = round((monotonic() - started) * 1000)
                    request_id = response.headers.get("x-request-id")
                    if request_id and ((key and key in request_id) or redact(request_id, 512) != request_id):
                        request_id = None
                    receipt.update(status=response.status_code, requestId=request_id, responseHeadersMs=headers_ms)
                    write_atomic(marker, canonical(receipt))
                    read_phase = "response_body"
                    if response.status_code == 200 and "text/event-stream" in response.headers.get("content-type", ""):
                        # Tolerate a compatible endpoint ignoring stream=False.
                        receipt["streaming"] = True
                        read_phase = "response_stream"
                        body = read_chat_stream(response, request, receipt, marker, started)
                    else:
                        # Some compatible endpoints still send a normal JSON response.
                        response.read()
                        body = None
                    receipt["responseCompleteMs"] = round((monotonic() - started) * 1000)
            if response.status_code == 202:
                write_atomic(marker, canonical(receipt))
                return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)
            receipt["state"] = "returned"
            write_atomic(marker, canonical(receipt))
            if response.status_code >= 300:
                code = response.status_code
                reason = {401:"authentication", 403:"authentication", 413:"payload_too_large", 429:"quota"}.get(code, "network" if code >= 500 else "unavailable")
                try:
                    detail = response.json().get("error") or {}
                except (ValueError, AttributeError):
                    detail = {}
                detail = detail if isinstance(detail, dict) else {}
                error_code = detail.get("code")
                if error_code == "model_not_found":
                    reason = "model_not_found"
                elif error_code == "insufficient_quota":
                    reason = "quota"
                message = str(detail.get("message") or "")
                if key:
                    message = message.replace(key, "[已隐藏]")
                return ExecOutcome(False, error_class=reason, diagnostic=redact(f"所选模型请求返回 HTTP {code} {message}".strip(), 500))
            body = body if body is not None else response.json()
            record_usage(receipt, body)
            choice = body["choices"][0]
            content = choice["message"].get("content")
            if isinstance(content, str) and content:
                write_atomic(request.workdir.parent / f"raw-response-{request.attempt}.txt", content.encode())
            if choice.get("finish_reason") == "length":
                return ExecOutcome(False, error_class="truncated_response", diagnostic="服务端达到输出长度上限")
            if content is None or isinstance(content, str) and not content.strip():
                return ExecOutcome(False, error_class="empty_response", diagnostic="所选 API 返回了空回复")
            if request.reply_format in TEXT_FORMATS:
                if choice.get("finish_reason") not in ("stop", None) or choice["message"].get("refusal"):
                    return ExecOutcome(False, error_class="truncated_response", diagnostic="未正常结束本次回复")
                return text_result(content, reported_model=body.get("model"))
            raw = content.strip()
            if raw.startswith("```") and raw.endswith("```"):
                raw = raw.split("\n", 1)[-1][:-3].strip()
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError("需要 JSON 对象")
            return ExecOutcome(True, structured=result, reported_model=body.get("model"))
        except httpx.TransportError as error:
            receipt.update(transportError=type(error).__name__, errorPhase=read_phase,
                           elapsedMs=round((monotonic() - started) * 1000))
            if isinstance(error, httpx.TimeoutException):
                receipt["timeoutPhase"] = TIMEOUT_PHASES.get(type(error), read_phase)
            not_sent = read_phase == "response_headers" and isinstance(
                error, (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ConnectError))
            if not_sent:
                receipt["state"] = "not_sent"
            write_atomic(marker, canonical(receipt))
            if not_sent:
                return ExecOutcome(False, error_class="network", diagnostic="未能连接所选 API，请求未发送")
            return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            receipt.update(errorPhase=read_phase, parseError=True, elapsedMs=round((monotonic() - started) * 1000))
            if read_phase == "response_stream" and not receipt.get("streamComplete"):
                write_atomic(marker, canonical(receipt))
                return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)
            receipt["state"] = "returned"
            write_atomic(marker, canonical(receipt))
            return ExecOutcome(False, error_class="schema", diagnostic="所选 API 回包缺少有效的 JSON 对象")
        finally:
            receipt["totalMs"] = round((monotonic() - started) * 1000)
            if "lastTextMs" in receipt:
                receipt["textDurationMs"] = receipt["lastTextMs"] - receipt["firstTextMs"]
            write_atomic(marker, canonical(receipt))
