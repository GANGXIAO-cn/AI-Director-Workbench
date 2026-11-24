"""Explicit recovery of a finished, unknown expert API call; keep all receipts."""
from contextlib import contextmanager
import fcntl
import json
import time

from .storage import canonical, write_atomic


@contextmanager
def request_lock(folder, purpose):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (purpose + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("本次专家请求仍在处理中，请等待原请求") from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def attempt(folder, purpose):
    path = folder / (purpose + "-request.json")
    return json.loads(path.read_bytes()).get("attempt", 1) if path.is_file() else 1


def pending_expert(folder):
    number = attempt(folder, "video_decision")
    path = folder / f"api-dispatch-{number}.json"
    if not path.is_file():
        return None
    receipt = json.loads(path.read_bytes())
    # Only compatible calls whose local transport has already failed qualify.
    # Background responses must retain their original retrieval path.
    if (receipt.get("state") != "submitted" or not receipt.get("transportError")
            or "totalMs" not in receipt or receipt.get("background")
            or receipt.get("api") == "responses"
            or not str(receipt.get("provider", "")).startswith("api:")):
        return None
    return dict(attempt=number, clientRequestId=receipt.get("clientRequestId"))


def authorize_expert_retry(folder):
    with request_lock(folder, "video_decision"):
        prior = pending_expert(folder)
        if not prior:
            raise ValueError("没有已结束且结果未知的兼容 API 专家请求可补发")
        number = max([prior["attempt"], *[
            int(p.stem.rsplit("-", 1)[1]) for p in folder.glob("api-dispatch-*.json")
        ]]) + 1
        record = dict(attempt=number, authorizedAt=time.time(),
                      previous=prior, policy="explicit_resubmission", originalState="submission_unknown")
        write_atomic(folder / f"video_decision-resubmission-{number}.json", canonical(record))
        write_atomic(folder / "video_decision-request.json", canonical(record))
        return record
