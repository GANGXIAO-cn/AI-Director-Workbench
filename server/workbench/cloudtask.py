"""Timing and read-only recovery for an already accepted RunningHub task."""
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .storage import canonical, write_atomic

EXPIRED_TASK_QUERY_SECONDS = 5
VIDEO_GENERATION_TIMEOUT = 60 * 60
VIDEO_WAIT_MESSAGE = "视频生成已等待 1 小时，可继续查询原任务"


class PollInterrupted(Exception):
    """Service shutdown. The next worker can continue with the saved task ID."""


class GenerationTimedOut(Exception):
    """The workbench's generation deadline elapsed without a final output."""

    def __init__(self, deadline, query_code=None):
        self.deadline = deadline
        self.query_code = query_code


def timing(folder):
    path = folder / "cloud-task.json"
    return json.loads(path.read_bytes()) if path.is_file() else {}


def retry_token(receipt, version, state):
    """Bind a click to the displayed attempt, including identical rejections without task IDs."""
    try:
        stamp = receipt.stat().st_mtime_ns
    except FileNotFoundError:
        stamp = 0
    return f"{version}-{state}-{stamp}"


def fetch_output(
    hub, task, pending: Path, node, *, file_type=None, submitted_at=None, stop=None,
    generation_timeout=None,
):
    folder = pending.parent
    state = timing(folder)
    if state.get("task") != str(task):
        state = dict(
            task=str(task),
            startedAt=submitted_at if submitted_at is not None else time.time(),
            observedOnly=submitted_at is None,
        )
        write_atomic(folder / "cloud-task.json", canonical(state))

    def update(**values):
        if any(state.get(k) != v for k, v in values.items()):
            state.update(values)
            write_atomic(folder / "cloud-task.json", canonical(state))

    def wait(seconds):
        if stop is None:
            time.sleep(seconds)
        elif stop.wait(seconds):
            raise PollInterrupted()

    deadline = None
    if generation_timeout is not None and (
        not state.get("endedAt") or state.get("generationStatus") == "timed_out"
    ):
        deadline = state["startedAt"] + generation_timeout

    def remaining_wait(seconds):
        if deadline is None:
            return seconds
        return min(seconds, max(0, deadline - time.time()))

    def check_deadline(code=None):
        if deadline is not None and time.time() >= deadline:
            raise GenerationTimedOut(deadline, code)

    def finish_generation():
        nonlocal deadline
        if state.get("generationStatus") == "timed_out":
            update(endedAt=time.time(), generationStatus="finished")
        elif not state.get("endedAt"):
            update(endedAt=time.time())
        deadline = None

    queried = False
    last_code = None
    while True:
        wait(remaining_wait(max(0, state.get("nextCheck", 0) - time.time())))
        phase = "查询"
        try:
            if deadline is None:
                result = hub.query(task)
            else:
                if queried:
                    check_deadline(last_code)
                # Only a fresh receive/recovery may inspect an already overdue task.
                remaining = deadline - time.time()
                timeout = remaining if remaining > 0 else EXPIRED_TASK_QUERY_SECONDS
                queried = True
                result = hub.query(task, timeout=timeout)
            code = str(result.get("code"))
            last_code = code
            if code in ("804", "813", "IN_QUEUE", "IN_PROGRESS", "RESULT_PENDING") or (code == "0" and not result.get("data")):
                check_deadline(code)
                if code in ("IN_QUEUE", "IN_PROGRESS", "RESULT_PENDING"):
                    update(phase={"IN_QUEUE": "云端排队", "IN_PROGRESS": "正在生成", "RESULT_PENDING": "正在取结果"}[code])
                update(failures=0, retryMessage="", nextCheck=0)
                wait(remaining_wait(12))
                continue
            if code != "0":
                if code in ("805", "FAILED", "CANCELLED"):
                    finish_generation()
                elif code != "807":
                    check_deadline(code)
                update(failures=0, retryMessage="", nextCheck=0)
                return result
            outputs = [
                r["fileUrl"]
                for r in result["data"]
                if isinstance(r, dict) and str(r.get("nodeId")) == node
                and (not file_type or str(r.get("fileType", "")).lower() == file_type)
                and urlsplit(r.get("fileUrl", "")).scheme == "https"
            ]
            if len(outputs) != 1:
                if generation_timeout is None:
                    finish_generation()
                check_deadline(code)
                raise ValueError("未找到唯一的云端正式输出文件")
            finish_generation()
            wait(0)
            phase = "下载"
            update(phase=phase)
            with hub.client.stream("GET", outputs[0]) as response:
                response.raise_for_status()
                with pending.open("wb") as target:
                    for chunk in response.iter_bytes():
                        target.write(chunk)
            update(failures=0, retryMessage="", nextCheck=0)
            return result
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            check_deadline()
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
                if status not in (408, 425, 429) and not 500 <= status < 600:
                    if getattr(hub, "protocol", "") == "fal-queue":
                        raise ValueError(f"{phase}失败（HTTP {status}），请核对原任务") from None
                    raise
                reason = f"HTTP {status}"
            else:
                reason = "连接超时或中断"
            failures = state.get("failures", 0) + 1
            delay = min(300, 24 * 2 ** min(failures - 1, 4))
            update(
                failures=failures,
                nextCheck=time.time() + remaining_wait(delay),
                retryMessage=f"{phase}遇到{reason}，自动重查原任务",
            )
