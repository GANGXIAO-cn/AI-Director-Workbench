"""Non-streaming official OpenAI calls: one background POST, then GET by ID."""
import json
import re
from time import monotonic, sleep, time
from uuid import uuid4

import httpx

from .base import TEXT_FORMATS, text_result, ExecOutcome
from .chat_api import UNKNOWN_REPLY, record_usage
from ..storage import canonical, write_atomic


TERMINAL = {"completed", "failed", "incomplete", "cancelled"}


def input_content(content):
    if isinstance(content, str):
        return content
    return [p if p["type"] == "input_audio" else
            dict(type="input_text", text=p["text"]) if p["type"] == "text" else
            dict(type="input_image", image_url=p["image_url"]["url"]) for p in content]


def response_metadata(receipt, body):
    response_id = body.get("id")
    if isinstance(response_id, str) and re.fullmatch(r"resp_[A-Za-z0-9_-]+", response_id):
        if receipt.get("responseId") not in (None, response_id):
            raise ValueError("返回了不同任务的结果")
        receipt["responseId"] = response_id
    receipt["responseStatus"] = body.get("status")
    usage = body.get("usage")
    normalized = dict(body)
    if isinstance(usage, dict):
        normalized["usage"] = {
            "prompt_tokens": usage.get("input_tokens"),
            "completion_tokens": usage.get("output_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "prompt_tokens_details": usage.get("input_tokens_details"),
            "completion_tokens_details": usage.get("output_tokens_details"),
        }
    record_usage(receipt, normalized)


def finish(body, request, receipt):
    response_metadata(receipt, body)
    text = "".join(part.get("text", "") for item in body.get("output", [])
                   if item.get("type") == "message" and item.get("role") == "assistant"
                   for part in item.get("content", []) if part.get("type") == "output_text")
    if text:
        write_atomic(request.workdir.parent / f"raw-response-{request.attempt}.txt", text.encode())
        receipt["outputChars"] = len(text)
    receipt["state"] = "returned"
    if body.get("status") != "completed":
        state = body.get("status")
        reason = {"incomplete": "服务端返回未完成结果，已保留原文，未重新提交",
                  "failed": "服务端确认原任务失败，未重新提交",
                  "cancelled": "原任务已取消"}.get(state, "服务端未确认任务完成")
        return ExecOutcome(False, error_class="truncated_response" if state == "incomplete" else "unavailable",
                           diagnostic=reason)
    if not text.strip():
        return ExecOutcome(False, error_class="empty_response", diagnostic="所选 API 返回了空回复")
    return decode_output(text, body.get("model"), receipt.get("replyFormat", "legacy-v1"))


def decode_output(text, model, reply_format="legacy-v1"):
    if reply_format in TEXT_FORMATS:
        return text_result(text, reported_model=model)
    raw = text.strip()
    if raw.startswith("```") and raw.endswith("```"):
        raw = raw.split("\n", 1)[-1][:-3].strip()
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("需要 JSON 对象")
    return ExecOutcome(True, structured=result, reported_model=model)


def retrieve_background(request, receipt, key):
    """Check a previously accepted Responses job once, without resubmitting the input."""
    from ..providers import OPENAI_BASE, client_options

    response_id = receipt["responseId"]
    if not re.fullmatch(r"resp_[A-Za-z0-9_-]+", response_id):
        return ExecOutcome(False, error_class="submission_unknown", diagnostic="原任务编号无效，未重新提交")
    marker = request.workdir / f"api-dispatch-{request.attempt}.json"
    headers = {"Authorization": "Bearer " + key} if key else {}
    receipt["retrievalCount"] = receipt.get("retrievalCount", 0) + 1
    try:
        with httpx.Client(**client_options(receipt.get("proxy","off")), timeout=min(30, request.timeout)) as client:
            response = client.get(OPENAI_BASE + "/responses/" + response_id, headers=headers)
        receipt["retrieveStatus"] = response.status_code
        if response.status_code == 200:
            body = response.json()
            if body.get("id") != response_id:
                return ExecOutcome(False, error_class="submission_unknown", diagnostic="返回任务编号不符，已保留原回执")
            response_metadata(receipt, body)
            if body.get("status") in TERMINAL:
                receipt.update(waitingResult=False, retrieved=True, recovered=True)
                return finish(body, request, receipt)
        elif 400 <= response.status_code < 500 and response.status_code not in (408, 429):
            return ExecOutcome(False, error_class="submission_unknown",
                               diagnostic=f"原任务查询返回 HTTP {response.status_code}，未重新提交")
    except httpx.TransportError as exc:
        receipt["retrieveError"] = type(exc).__name__
    except (ValueError, TypeError, AttributeError):
        receipt["retrieveParseError"] = True
        if receipt.get("state") == "returned":
            return ExecOutcome(False, error_class="schema", diagnostic="原任务已结束，但回包缺少有效 JSON 对象")
    finally:
        write_atomic(marker, canonical(receipt))
    return ExecOutcome(False, error_class="pending", diagnostic="原任务暂未取回，稍后继续按原编号查询")


def start_background(request, config, key, content):
    from ..providers import client_options
    marker = request.workdir / f"api-dispatch-{request.attempt}.json"
    # Never reinterpret an unresolved old Chat Completions call as a new Responses call.
    if marker.is_file():
        saved = json.loads(marker.read_bytes())
        same = (saved.get("api") == "responses" and saved.get("runId") == request.run_id
                and saved.get("binding") == config["binding"] and saved.get("provider") == "api:" + config["id"]
                and saved.get("purpose") == request.purpose and saved.get("attempt") == request.attempt)
        if saved.get("state") == "submitted":
            return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)
        if same and saved.get("responseStatus") == "completed" and saved.get("replyFormat") in TEXT_FORMATS:
            raw = request.workdir.parent / f"raw-response-{request.attempt}.txt"
            if raw.is_file():
                return decode_output(raw.read_bytes().decode(), saved.get("reportedModel"), saved["replyFormat"])
            return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)
    receipt = dict(provider="api:" + config["id"], binding=config["binding"], model=request.model,
                   effort=request.effort, state="submitted", clientRequestId=str(uuid4()),
                   startedAt=time(), proxy=config.get("proxy","off"), streaming=False, background=True, api="responses",
                   replyFormat=request.reply_format, purpose=request.purpose, kind=request.kind, runId=request.run_id, attempt=request.attempt)
    headers = {"X-Client-Request-Id": receipt["clientRequestId"]}
    if key:
        headers["Authorization"] = "Bearer " + key
    payload = dict(model=request.model, input=[dict(role="user", content=input_content(content))],
                   background=True, stream=False)
    if request.effort:
        payload["reasoning"] = dict(effort=request.effort)
    url = config["base_url"].rstrip("/") + "/responses"
    started = monotonic()
    phase = "response_headers"
    body = None

    def elapsed():
        return round((monotonic() - started) * 1000)

    def save():
        write_atomic(marker, canonical(receipt))

    def disconnected(error):
        receipt.update(transportError=type(error).__name__, errorPhase=phase,
                       disconnectedMs=elapsed())
        save()

    save()
    try:
        with httpx.Client(**client_options(config.get("proxy","off")), timeout=request.timeout) as client:
            try:
                with client.stream("POST", url, headers=headers, json=payload) as response:
                    receipt.update(status=response.status_code, responseHeadersMs=elapsed())
                    rid = response.headers.get("x-request-id")
                    if rid and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", rid) and (not key or key not in rid):
                        receipt["requestId"] = rid
                    save()
                    if response.status_code >= 300:
                        receipt["state"] = "returned"
                        reason = {401:"authentication", 403:"authentication", 413:"payload_too_large", 429:"quota"}.get(response.status_code, "unavailable")
                        return ExecOutcome(False, error_class=reason,
                                           diagnostic=f"所选 API 返回 HTTP {response.status_code}，未重新提交")
                    phase = "response_body"
                    response.read()
                    body = response.json()
                    response_metadata(receipt, body)
                    if receipt.get("responseId"):
                        receipt["acceptedMs"] = elapsed()
                    save()
            except httpx.TransportError as error:
                disconnected(error)
                if not receipt.get("responseId"):
                    if phase == "response_headers" and isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                        receipt["state"] = "not_sent"
                        return ExecOutcome(False, error_class="network", diagnostic="未能连接所选 API，请求未发送")
                    return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)
            except (ValueError, KeyError, TypeError, AttributeError):
                receipt["parseError"] = True
                if not receipt.get("responseId"):
                    return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)

            # Poll only the accepted job. Generation is submitted exactly once.
            if receipt.get("responseStatus") not in TERMINAL:
                if not receipt.get("responseId"):
                    return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)
                receipt["waitingResult"] = True
                phase = "response_retrieve"
                deadline = monotonic() + request.timeout
                save()
                while monotonic() < deadline:
                    receipt["retrievalCount"] = receipt.get("retrievalCount", 0) + 1
                    try:
                        result = client.get(url + "/" + receipt["responseId"], headers=headers,
                                            timeout=min(30, max(.1, deadline - monotonic())))
                        receipt["retrieveStatus"] = result.status_code
                        if result.status_code == 200:
                            candidate = result.json()
                            if candidate.get("id") != receipt["responseId"]:
                                raise ValueError("任务编号不符")
                            response_metadata(receipt, candidate)
                            body = candidate
                            if receipt.get("responseStatus") in TERMINAL:
                                receipt["retrieved"] = True
                                receipt["recovered"] = "transportError" in receipt
                                break
                        elif result.status_code in (400, 401, 403, 404):
                            break
                    except httpx.TransportError as error:
                        disconnected(error)
                    except (ValueError, KeyError, TypeError, AttributeError):
                        receipt["retrieveParseError"] = True
                    save()
                    sleep(min(2, max(0, deadline - monotonic())))
                receipt["waitingResult"] = False
            if receipt.get("responseStatus") not in TERMINAL:
                return ExecOutcome(False, error_class="submission_unknown",
                                   diagnostic="原任务已受理，暂未取回完整结果；已保存任务编号，未重新提交")
            receipt["responseCompleteMs"] = elapsed()
            if "acceptedMs" in receipt:
                receipt["resultWaitMs"] = receipt["responseCompleteMs"] - receipt["acceptedMs"]
            return finish(body, request, receipt)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        receipt.update(parseError=True, errorPhase=phase)
        if receipt.get("responseStatus") in TERMINAL:
            receipt["state"] = "returned"
            return ExecOutcome(False, error_class="schema", diagnostic="原任务已结束，但回包缺少有效 JSON 对象")
        return ExecOutcome(False, error_class="submission_unknown", diagnostic=UNKNOWN_REPLY)
    finally:
        receipt["totalMs"] = elapsed()
        save()
