"""Persist the identity and outcome of a remake model call, including remote jobs."""
import fcntl
import hashlib
import json
from pathlib import Path
import re
from dataclasses import replace
from time import monotonic, sleep, time

from .errors import Rejected
from .executors.base import ExecOutcome
from .storage import canonical, write_atomic


def dispatch(store, state, role, executor, request):
    folder = request.workdir
    if folder.name != "work":
        images = [(str(p), Path(p).stat().st_mtime_ns) for p in request.images]
        identity = hashlib.sha256(canonical([request.prompt,request.schema,images])).hexdigest()
        folder = folder / identity / "work"
        request = replace(request,workdir=folder)
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/"remake-call.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(),fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Rejected("该调用仍在处理中，请稍后查询")
        return _dispatch(store,state,role,executor,request)


def _dispatch(store,state,role,executor,request):
    folder = request.workdir
    provider = getattr(executor, "name", "")
    effort = store._effective_models(state.get("models", {})).get(role + "Effort") or None
    connection = store.wb.run_connection(provider, request.model, effort) if hasattr(store.wb, "run_connection") else {}
    log = folder / "remake-call.json"
    previous = json.loads(log.read_bytes()) if log.exists() else {}
    attempt = previous.get("attempt", 1)
    marker = folder / f"api-dispatch-{attempt}.json"
    prior = json.loads(marker.read_bytes()) if marker.exists() else {}
    request = replace(request, effort=effort, connection=connection, attempt=attempt)
    if not prior and previous.get("errorClass") in ("submission_unknown","pending"):
        raise Rejected("原请求结果待核对，已保留回执")
    resuming = prior.get("state") == "submitted"
    if resuming:
        if prior.get("provider") != provider or prior.get("model") != request.model or (prior.get("binding") and prior["binding"] != connection.get("binding", prior["binding"])):
            raise Rejected("原请求仍待核对，请先恢复原连接")
        if prior.get("api") != "responses" or not prior.get("responseId"):
            raise Rejected("请求已发送，结果待核对，已保留原回执")
        from .executors.responses_api import retrieve_background
        result = retrieve_background(request, prior, executor.key(executor.config()))
    elif prior.get("responseStatus") == "completed" and (folder.parent / f"raw-response-{attempt}.txt").is_file() and (not previous.get("finished") or folder.parent.name.startswith(("batch-","pair-"))):
        from .executors.responses_api import decode_output
        result = decode_output((folder.parent / f"raw-response-{attempt}.txt").read_bytes().decode(), prior.get("reportedModel"), prior.get("replyFormat"))
    else:
        if previous or prior:
            attempt += 1
            request = replace(request, attempt=attempt)
            marker = folder / f"api-dispatch-{attempt}.json"
        if request.reply_format == "text-v2" and "只交一个 JSON 对象，不写栏目头" in request.prompt:
            request = replace(request,schema=None)
        elif request.reply_format == "text-v2":
            request = replace(request, schema=None, prompt=request.prompt.rsplit("Return JSON with field",1)[0]
                              + "Return the complete six-section English prompt as plain text.")
        info = dict(replyFormat=request.reply_format, role=role, provider=provider, model=request.model, effort=effort, attempt=attempt, runId=request.run_id,
                    images=[str(p) for p in request.images], startedAt=time())
        write_atomic(log, canonical(info))
        result = executor.start(request)
    info = json.loads(log.read_bytes()) if log.exists() else dict(role=role, attempt=attempt)
    receipt = json.loads(marker.read_bytes()) if marker.exists() else {}
    # Unattended visual analysis keeps retrieving the same accepted response after the initial wait.
    if (request.follow_background_receipt and not result.ok and receipt.get("api") == "responses"
            and receipt.get("state") == "submitted" and receipt.get("responseId")
            and result.error_class in ("pending", "submission_unknown")
            and (not resuming or result.error_class == "pending")):
        from .executors.responses_api import retrieve_background
        deadline = monotonic() + 600
        while True:
            result = retrieve_background(request, receipt, executor.key(executor.config()))
            if result.error_class != "pending" or monotonic() >= deadline:
                break
            sleep(min(15, max(0, deadline - monotonic())))
    if request.follow_background_receipt and result.error_class == "pending" and receipt.get("responseId"):
        waited = int(max(0, time() - receipt.get("startedAt", time())))
        result.diagnostic = f"服务端处理中，已等 {waited} 秒。重试会按原任务编号继续查询。"
    if result.ok and result.text is not None and request.reply_format == "text-v2":
        from .intake import single_text
        if "只交一个 JSON 对象，不写栏目头" in request.prompt:
            from .segmentintake import unbox
            result.structured = json.loads(unbox(result.text))
        else:
            result.structured = {"promptText": single_text(result.text,"promptText")}
    info.update(finished=result.ok, reportedModel=result.reported_model or receipt.get("reportedModel"),
                usage=receipt.get("usage") or getattr(result, "usage", None), error=result.diagnostic)
    result.usage = info["usage"]
    info.update(endedAt=time(),retrievalCount=receipt.get("retrievalCount",0), remoteState=receipt.get("state"),
                responseStatus=receipt.get("responseStatus"), errorClass=result.error_class)
    write_atomic(log, canonical(info))
    write_atomic(folder / f"remake-call-{attempt}.json",canonical(info))
    if not result.ok and receipt.get("responseId") and receipt.get("state") == "submitted":
        waited = int(max(0, time()-receipt.get("startedAt",time())))
        if request.follow_background_receipt:
            return result
        return ExecOutcome(False, error_class="pending", diagnostic=f"服务端处理中，已等 {waited} 秒。原请求已保留")
    if not result.ok:
        result.diagnostic = f"{'看画面' if role=='vision' else '写文字'} · {request.model or provider} · {result.diagnostic or result.error_class}"
    return result


def receipts(store,session):
    root = store._dir(session)
    rows = []
    for path in root.rglob("remake-call.json"):
        entries = list(path.parent.glob("remake-call-*.json"))
        latest = json.loads(path.read_bytes())
        if not (path.parent/f"remake-call-{latest['attempt']}.json").exists():
            entries.append(path)
        for entry in entries:
            info = json.loads(entry.read_bytes())
            rows.append(dict(role=info["role"], model=info.get("model"), provider=info.get("provider"),
                reportedModel=info.get("reportedModel"), effort=info.get("effort"), usage=info.get("usage"),
                stage=str(path.parent.relative_to(root)), run=info.get("runId"), startedAt=info.get("startedAt",0),
                images=len(info.get("images",[])), queries=info.get("retrievalCount",0),
                error=info.get("error"),status=info.get("responseStatus") or info.get("remoteState") or
                ("完成" if info.get("finished") else "处理中" if not info.get("endedAt") else "失败")))
    return sorted(rows,key=lambda row:row["startedAt"],reverse=True)


def reading_connection(executor, model):
    provider = getattr(executor, "name", "")
    binding = executor.config().get("binding") if provider.startswith("api:") else None
    return dict(provider=provider, model=model, binding=binding)


def same_reader(receipt, reader):
    return (receipt.get("provider") == reader["provider"] and receipt.get("model") == reader["model"]
            and (reader["binding"] is None or receipt.get("binding") == reader["binding"]))


def reading_workdir(work, reader):
    # Existing batches predate per-connection work directories. Resume their original call in place.
    log = work/"remake-call.json"
    if log.is_file():
        info = json.loads(log.read_bytes())
        marker = work/f"api-dispatch-{info.get('attempt', 1)}.json"
        receipt = json.loads(marker.read_bytes()) if marker.is_file() else info
        if same_reader(receipt, reader):
            return work
    key = hashlib.sha256(canonical(reader)).hexdigest()[:24]
    return work.parent.with_name(f"{work.parent.name}-{key}")/"work"


def recover_legacy_batch(store, directory, request, single_batch, reader):
    """Old work folders used random names and had no batch index."""
    pending = []
    for pattern in ("*/work/api-dispatch-*.json","all-frames/*/work/api-dispatch-*.json"):
        for marker in directory.glob(pattern):
            if re.fullmatch("[0-9a-f]{32}",marker.parent.parent.name):
                receipt = json.loads(marker.read_bytes())
                if not same_reader(receipt,reader):
                    continue
                if receipt.get("state") == "submitted" or (receipt.get("recovered") and
                        receipt.get("responseStatus")=="completed" and marker.parent.parent.parent.name=="all-frames"):
                    pending.append((marker,receipt))
    if not pending:
        return None
    if len(pending) != 1:
        raise Rejected("多个历史请求待核对，请先停止原分析并重试")
    marker, receipt = pending[0]
    if receipt.get("api") != "responses" or not receipt.get("responseId"):
        status = f"HTTP {receipt['status']}" if receipt.get("status") else "未收到 HTTP 状态码"
        raise Rejected(f"{receipt['model']} 的历史请求{status}，没有可查询的任务号。请先核对原请求，确认未接单或已失败后，可沿用原型号重新确认分段。")
    executor = store.wb.executors.get(receipt["provider"])
    if not executor or executor.config()["binding"] != receipt["binding"]:
        raise Rejected("历史请求的原连接不可用")
    from .executors.responses_api import retrieve_background,decode_output
    raw = marker.parent.parent/f"raw-response-{receipt['attempt']}.txt"
    if single_batch and receipt.get("responseStatus")=="completed" and raw.is_file():
        return decode_output(raw.read_bytes().decode(),receipt.get("reportedModel"),receipt.get("replyFormat"))
    out = retrieve_background(replace(request,workdir=marker.parent,attempt=receipt["attempt"]),receipt,executor.key(executor.config()))
    if receipt.get("state") == "submitted":
        raise Rejected("服务端处理中，历史请求尚未结束")
    if out.ok and marker.parent.parent.parent.name=="all-frames":
        if single_batch:
            return out
        raise Rejected("已取回旧版回执，但旧版未记录帧号范围，请核对历史分析后重试")
    return None


def cancel_pending(store, session_id, reader=None):
    """Only cancel existing official Responses jobs in this session's source analysis."""
    from .providers import OPENAI_BASE, client_options
    from .executors.responses_api import TERMINAL, retrieve_background
    from .executors.base import ExecRequest
    import httpx

    for marker in (store._dir(session_id) / "vision_run").glob("*/**/work/api-dispatch-*.json"):
        prior = json.loads(marker.read_bytes())
        if reader is not None and not same_reader(prior, reader):
            continue
        if prior.get("state") != "submitted":
            continue
        rid = prior.get("responseId", "")
        if prior.get("api") != "responses" or not re.fullmatch(r"resp_[\w-]+", rid):
            raise Rejected("原请求的取消状态无法确认，请先核对回执")
        executor = store.wb.executors.get(prior["provider"])
        if executor is None or executor.config()["binding"] != prior["binding"]:
            raise Rejected("原连接失效，无法确认取消")
        key = executor.key(executor.config())
        req = ExecRequest("recover","create","draft","",None,"ephemeral",marker.parent,attempt=prior["attempt"])
        out = retrieve_background(req,prior,key)
        if out.ok or prior.get("responseStatus") in TERMINAL:
            continue
        with httpx.Client(**client_options(prior.get("proxy","off")),timeout=20) as client:
            res = client.post(OPENAI_BASE+"/responses/"+rid+"/cancel",headers={"Authorization":"Bearer "+key})
        # Re-read even when cancel raced with completion.
        out = retrieve_background(req,prior,key)
        if not out.ok and prior.get("responseStatus") not in TERMINAL:
            raise Rejected(f"原任务尚未确认停止（HTTP {res.status_code}），没有重发")
