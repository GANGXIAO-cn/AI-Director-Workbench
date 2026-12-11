"""Read-only views and execution checkpoints for the first remake step."""
import fcntl
import hashlib
import json
import time
from contextlib import contextmanager
from pathlib import Path

from .remake_plan import PLAN_FILENAME
from .storage import canonical, write_atomic


def clip_stem(segment, revision):
    return f"{segment['id']}-{round(segment['start']*1000)}-{round(segment['end']*1000)}-{revision}"


def _revision(state):
    source = Path(state.get("video", {}).get("path") or "")
    return source.stat().st_mtime_ns if source.is_file() else None


def _basis(state, revision):
    clips = [clip_stem(s, revision) for s in state["segments"]]
    return hashlib.sha256(canonical([clips, state.get("initialInstructions", "")])).hexdigest()


def _interrupted(data):
    data.update(status="interrupted", label="分析已中断，已保存的分段可继续使用")
    for row in data["segments"]:
        if row["status"] == "running":
            row["status"] = "interrupted"
    return data


def _ready(state):
    observations = state.get("backgroundDescriptions", {})
    return state.get("step", 1) >= 2 and all(
        observations.get(seg["id"], {}).get("bounds") == [seg["start"], seg["end"]] for seg in state["segments"])


def _legacy(folder, state, revision):
    """Old sessions have per-cut outputs but no phase timestamps or live reporter."""
    if revision is None or not (folder / "vision_run").is_dir():
        return None
    rows, events = [], []
    for seg in state["segments"]:
        result = folder / "vision_run" / clip_stem(seg, revision) / "analysis.json"
        row = dict(id=seg["id"], status="pending", retries=0)
        if result.is_file():
            at = result.stat().st_mtime
            row.update(status="done", finishedAt=at)
            events.append(dict(at=at, label=f"{seg['id']} 识别结果已保存"))
        rows.append(row)
    if not events:
        return None
    completed = len(events)
    ready = completed == len(rows) and _ready(state)
    plan = folder / PLAN_FILENAME
    expected = (state.get("adaptationPlan") or {}).get("basisHash")
    if ready and expected and plan.is_file():
        try:
            matches = json.loads(plan.read_bytes()).get("basisHash") == expected
        except (OSError, ValueError):
            matches = False
        if matches:
            events.append(dict(at=plan.stat().st_mtime, label="整集改编方案已保存"))
    events.sort(key=lambda event: event["at"])
    return dict(status="completed" if ready else "interrupted", phase="ready" if ready else "recognizing",
                label="素材卡已就绪" if ready else f"已保存 {completed}/{len(rows)} 段识别结果，可继续确认分段",
                completed=completed, total=len(rows), updatedAt=events[-1]["at"], segments=rows, history=events)


def read(folder, state, *, legacy=False):
    path = folder / "analysis-progress.json"
    if not path.is_file():
        return _legacy(folder, state, _revision(state)) if legacy else None
    revision = _revision(state)
    data = json.loads(path.read_bytes())
    if data["basis"] != _basis(state, revision):
        return _legacy(folder, state, revision) if legacy else None
    if data["status"] == "running":
        # Probe a separate reporter lock. Readers never contend with a director's confirm action.
        with (folder / "analysis-progress.lock").open("rb") as owner:
            try:
                fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                data = json.loads(path.read_bytes())
                if data["status"] == "running":
                    if data["phase"] == "binding" and _ready(state):
                        # The production save committed just before the worker stopped reporting.
                        data.update(status="completed", phase="ready", label="素材卡已就绪")
                    else:
                        _interrupted(data)
    return data


class AnalysisProgress:
    def __init__(self, folder, state):
        self.path = folder / "analysis-progress.json"
        revision = _revision(state)
        basis = _basis(state, revision)
        previous = json.loads(self.path.read_bytes()) if self.path.is_file() else {}
        now = time.time()
        self.rows = {s["id"]: dict(id=s["id"], status="pending", retries=0) for s in state["segments"]}
        for seg in state["segments"]:
            result = folder / "vision_run" / clip_stem(seg, revision) / "analysis.json"
            if result.is_file():
                self.rows[seg["id"]].update(status="done", finishedAt=result.stat().st_mtime, reused=True)
        self.data = dict(basis=basis, status="running", phase="preparing", startedAt=now,
                         completed=sum(r["status"] == "done" for r in self.rows.values()),
                         total=len(self.rows), segments=list(self.rows.values()), history=[])
        if previous.get("basis") == basis:
            self.data.update(history=previous["history"], startedAt=previous["startedAt"])
            for old in previous["segments"]:
                row = self.rows[old["id"]]
                row["retries"] = old["retries"]
                if row["status"] == "done" and "startedAt" in old:
                    row["startedAt"] = old["startedAt"]
        self.record("正在准备原片分段")

    def record(self, label, **fields):
        now = time.time()
        self.data.update(fields, label=label, updatedAt=now)
        self.data["history"].append(dict(at=now, label=label))
        write_atomic(self.path, canonical(self.data))

    def segment(self, sid, status, *, error=None, saved_at=None, reused=False):
        row = self.rows[sid]
        index = self.data["segments"].index(row) + 1
        if status == "running":
            row.update(startedAt=time.time())
            action = "正在识别"
        elif status == "done":
            row.update(finishedAt=saved_at, reused=reused)
            action = "已复用" if reused else "已保存"
        else:
            row.update(finishedAt=time.time(), error=error)
            action = "识别失败"
        row["status"] = status
        completed = sum(r["status"] == "done" for r in self.rows.values())
        label = f"{action}第 {index}/{len(self.rows)} 段 · 已完成 {completed} 段"
        self.record(label if not error else f"{label} · {error}", completed=completed)

    def retry(self, sid, attempt):
        self.rows[sid]["retries"] += 1
        self.record(f"{sid} 画面分析超时，正在第 {attempt} 次重试 · 已完成 {self.data['completed']}/{len(self.rows)} 段")

    @classmethod
    @contextmanager
    def track(cls, folder, state):
        with (folder / "analysis-progress.lock").open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            progress = cls(folder, state)
            try:
                yield progress
            except Exception as exc:
                reason = str(exc)[:1200]
                for row in progress.rows.values():
                    if row["status"] == "running":
                        row.update(status="failed", error=reason, finishedAt=time.time())
                label = {"preparing": "原片分段准备未完成", "recognizing": "分段识别未完成",
                         "planning": "整集改编未完成", "binding": "素材卡准备未完成"}[progress.data["phase"]]
                progress.record(label, status="failed", error=reason)
                raise
            else:
                progress.record("素材卡已就绪", status="completed", phase="ready")
