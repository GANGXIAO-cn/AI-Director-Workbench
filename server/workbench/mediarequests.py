"""Unified dispatch and manual recovery of finished, unknown media/finecut text calls; keep all receipts."""
from contextlib import contextmanager
from dataclasses import replace
import fcntl
import json
import time

from .storage import canonical, write_atomic

PROCESS_STARTED_AT = time.time()


@contextmanager
def request_lock(folder, purpose, *, wait=False):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (purpose + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("本次请求仍在处理中，请等待原请求") from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def attempt(folder, purpose):
    path = folder / (purpose + "-request.json")
    return json.loads(path.read_bytes()).get("attempt", 1) if path.is_file() else 1


def _infer_purpose(path, receipt):
    purpose = receipt.get("purpose")
    if purpose:
        return purpose
    parent_name = path.parent.name
    if parent_name == "expert":
        return "video_decision"
    if parent_name == "work" and path.parent.parent.name == "planning":
        return "video_continuity"
    return None


def next_attempt(folder, purpose, *, base_attempt=1):
    """Allocate a non-overwriting attempt number while preserving unresolved submission protection.

    - An explicitly authorized replacement uses its purpose-specific request pointer.
    - If any attempt >= authorized pointer for this purpose is still in 'submitted' state
      (unknown outcome), return it so the executor blocks automatic duplicate submission.
    - Otherwise, allocate max(existing api-dispatch-*.json) + 1 (at least base_attempt) so
      multi-role / multi-round calls sharing a folder never overwrite historical usage receipts.
    """
    authorized_floor = attempt(folder, purpose)
    current = max(authorized_floor, int(base_attempt or 1))
    has_pointer = purpose == "video_decision" or (folder / (purpose + "-request.json")).is_file()
    marker = folder / f"api-dispatch-{current}.json"
    if has_pointer and int(base_attempt or 1) <= 1:
        if not marker.is_file():
            return current
        try:
            state = json.loads(marker.read_bytes()).get("state")
        except (OSError, ValueError):
            state = None
        if state == "submitted":
            return current
    existing = []
    if folder.is_dir():
        for p in folder.glob("api-dispatch-*.json"):
            suffix = p.stem.rsplit("-", 1)[-1]
            if suffix.isdigit():
                existing.append(int(suffix))
    if not existing:
        return current
    # Preserve any unresolved submitted call in the same folder for this purpose.
    for num in sorted(existing, reverse=True):
        if num < authorized_floor:
            continue
        p = folder / f"api-dispatch-{num}.json"
        try:
            rec = json.loads(p.read_bytes())
        except (OSError, ValueError):
            continue
        if rec.get("state") == "submitted" and _infer_purpose(p, rec) == purpose:
            return num
    return max(max(existing) + 1, current)


def strict_output_schema(schema):
    """Close declared objects on a transport copy, including items inside arrays.

    Optional business fields use empty lists/strings or an already nullable type.
    Keep the original schema for receipt fingerprints and legacy result validation.
    """
    wire = dict(schema)
    if "properties" in schema:
        fields = {name: strict_output_schema(field) for name, field in schema["properties"].items()}
        wire.update(properties=fields, required=list(fields), additionalProperties=False)
    if "items" in schema:
        wire["items"] = strict_output_schema(schema["items"])
    if "anyOf" in schema:
        wire["anyOf"] = [strict_output_schema(branch) for branch in schema["anyOf"]]
    if "type" not in schema and schema.get("enum"):
        kinds = {type(value) for value in schema["enum"]}
        if kinds == {str}:
            wire["type"] = "string"
        elif kinds == {int}:
            wire["type"] = "integer"
    return wire


def run_call(
    executor,
    request,
    *,
    base_attempt=1,
    error_prefix=None,
    unknown_message=None,
    retryable_classes=None,
):
    """Unified bottom-layer model dispatch for all video, continuity, rework, and finecut calls.

    Guarantees:
    - Non-overwriting attempt allocation and unresolved-dispatch protection via `next_attempt`.
    - Any `submission_unknown` immediately raises `MediaSubmissionUnknown` (never auto-retried).
    - Other failures raise `MediaCallError` (or `ValueError` when `retryable_classes` restricts transient retries).
    """
    from .videoreview import MediaCallError, MediaSubmissionUnknown

    req_attempt = next_attempt(request.workdir, request.purpose, base_attempt=base_attempt)
    req = replace(request, attempt=req_attempt)
    if req.schema and getattr(executor, "strict_schema", False):
        req.schema = strict_output_schema(req.schema)
    result = executor.start(req)
    if not result.ok:
        if result.error_class == "submission_unknown":
            raise MediaSubmissionUnknown(
                unknown_message
                or f"{request.purpose} 请求结果未知，已停止自动重试；手动恢复可重新提交未完成请求，保留已有成果"
            )
        detail = str(result.diagnostic or result.error_class)[:300]
        msg = (error_prefix if error_prefix is not None else f"{request.purpose} 调用失败：") + detail
        if retryable_classes is not None and result.error_class not in retryable_classes:
            raise ValueError(msg)
        raise MediaCallError(msg)
    return result, req_attempt


def pending_request(folder, purpose):
    number = attempt(folder, purpose)
    candidates = [number]
    if folder.is_dir():
        for p in folder.glob("api-dispatch-*.json"):
            suffix = p.stem.rsplit("-", 1)[-1]
            if suffix.isdigit() and int(suffix) >= number and int(suffix) not in candidates:
                candidates.append(int(suffix))
    for num in sorted(candidates, reverse=True):
        path = folder / f"api-dispatch-{num}.json"
        if not path.is_file():
            continue
        try:
            receipt = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        started_at = receipt.get("startedAt")
        ended_in_prior_process = (
            isinstance(started_at, (int, float))
            and not isinstance(started_at, bool)
            and started_at < PROCESS_STARTED_AT
        )
        ended_locally = "totalMs" in receipt and bool(
            receipt.get("transportError") or receipt.get("parseError") or receipt.get("status") == 202
        )
        # Only compatible calls whose local request has already ended (either finalized
        # locally or orphaned by an earlier server process exit) qualify.
        # Background responses must retain their original retrieval path.
        if (
            receipt.get("state") != "submitted"
            or not (ended_locally or ended_in_prior_process)
            or receipt.get("background")
            or receipt.get("api") == "responses"
            or (_infer_purpose(path, receipt) or purpose) != purpose
            or not str(receipt.get("provider", "")).startswith("api:")
        ):
            continue
        return dict(attempt=num, clientRequestId=receipt.get("clientRequestId"))
    return None


def authorize_retry(folder, purpose):
    with request_lock(folder, purpose):
        prior = pending_request(folder, purpose)
        if not prior:
            raise ValueError("没有已结束且结果未知的兼容 API 请求可补发")
        number = max([
            prior["attempt"],
            *[
                int(p.stem.rsplit("-", 1)[1])
                for p in folder.glob("api-dispatch-*.json")
                if p.stem.rsplit("-", 1)[-1].isdigit()
            ],
        ]) + 1
        record = dict(
            attempt=number,
            authorizedAt=time.time(),
            previous=prior,
            policy="explicit_resubmission",
            originalState="submission_unknown",
        )
        write_atomic(folder / f"{purpose}-resubmission-{number}.json", canonical(record))
        write_atomic(folder / (purpose + "-request.json"), canonical(record))
        return record


def pending_expert(folder):
    return pending_request(folder, "video_decision")


def authorize_expert_retry(folder):
    return authorize_retry(folder, "video_decision")


def pending_media(folder):
    """Only ended compatible text calls under `folder` qualify; old authorized receipts stay unknown."""
    if not folder or not folder.is_dir():
        return []
    found = {}
    for path in folder.rglob("api-dispatch-*.json"):
        try:
            receipt = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        purpose = _infer_purpose(path, receipt)
        if not purpose:
            continue
        key = (path.parent, purpose)
        if key not in found:
            prior = pending_request(*key)
            if prior:
                found[key] = prior
    return list(found)


def authorize_media_retries(folder):
    records = []
    for work, purpose in pending_media(folder):
        records.append(authorize_retry(work, purpose))
    return records
