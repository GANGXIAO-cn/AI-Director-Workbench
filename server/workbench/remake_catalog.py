"""Lightweight remake cards. Archiving never rewrites a production state or moves media."""
import fcntl
import json
import re
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import remake_progress
from .db import connect
from .errors import Rejected
from .storage import canonical, write_atomic


STEP_LABELS = {1: "分镜切分", 2: "素材卡片", 3: "提示词", 4: "生成视频", 5: "精剪发布"}


def normalize_title(state):
    """Keep legacy filename placeholders consistent between cards and the workspace."""
    raw = str(state.get("title") or "").strip()
    if raw.startswith("拉片 · ") and re.fullmatch(r"[A-Za-z0-9_-]{16,}", raw.removeprefix("拉片 · ").strip()):
        code = state["code"] = state.get("code") or "R01"
        title = str((state.get("publishCopy") or {}).get("storyTitle") or "").strip()
        date = datetime.fromtimestamp(float(state.get("createdAt") or time.time())).strftime("%m%d")
        state["title"] = f"{code} · {title[:28]}" if title else f"{code} · 拉片 {date}"


@contextmanager
def catalog_lock(store):
    with (store.root / "catalog.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _archived(store):
    path = store.root / "archived.json"
    return set(json.loads(path.read_bytes())) if path.is_file() else set()


def _states(store, project_id):
    # Read each saved state once. Full load resolves models and walks all past media versions.
    for path in store.root.glob("*/state.json"):
        try:
            state = json.loads(path.read_bytes())
            if (not isinstance(state, dict) or state.get("id") != path.parent.name
                    or (project_id and state.get("projectId") != project_id)):
                continue
            normalize_title(state)
            yield path.parent, state
        except (OSError, ValueError, TypeError):
            continue


def _code(state):
    match = re.match(r"^(R\d+)\b", str(state.get("title") or ""), re.I)
    return state.get("code") or (match[1] if match else "")


def next_code(store, project_id):
    highest = count = 0
    for _, state in _states(store, project_id):
        count += 1
        match = re.fullmatch(r"R(\d+)", _code(state), re.I)
        if match:
            highest = max(highest, int(match[1]))
    return f"R{max(count, highest) + 1:02d}"


def _image_jobs(store):
    if not getattr(store.wb, "db_path", None):
        return set()
    with connect(store.wb.db_path) as db:
        return {r[0] for r in db.execute("SELECT DISTINCT session FROM remake_image_job WHERE state='active'")}


def _busy(path):
    # Only inspect existing locks. A reader must never create a work directory or lock file.
    try:
        with path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def _activity(store, folder, state, image_jobs):
    progress = remake_progress.read(folder, state)
    if progress and progress["status"] == "running":
        return progress["label"], progress["updatedAt"]
    running, label = store._session_running_info(state)
    if running:
        return label, None
    if state["id"] in image_jobs:
        return "素材生图中", None
    for filename, label in (("analysis.lock", "分段处理中"), ("prompt-build.lock", "生成提示词中"),
                            ("finecut/精剪操作.lock", "精剪中")):
        if _busy(folder / filename):
            return label, None
    return "", None


def _finished(state):
    output = (state.get("finecut") or {}).get("outputVideo")
    if not output:
        return False
    path = Path(output)
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _other_work(folder):
    """Manual comparisons and assistant calls can run independently of the selected video."""
    for path in folder.glob("generated_videos/*_run/comparison.json"):
        report = json.loads(path.read_bytes())
        if report.get("manual") and report.get("status") in ("queued", "running"):
            return True
    return any(_busy(lock) for lock in folder.rglob("remake-call.lock"))


def cards(store, project_id, *, include_archived=False):
    archived = _archived(store)
    image_jobs = _image_jobs(store)
    received = set()
    if project_id and getattr(store.wb, "db_path", None):
        from .spfeedback import received_sources
        with connect(store.wb.db_path) as db:
            # Standalone remake job stores need not contain publisher feedback.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sp_received'").fetchone():
                received = received_sources(db, project_id)
    rows = []
    for folder, st in _states(store, project_id):
        hidden = st["id"] in archived
        if hidden and not include_archived:
            continue
        label, updated = _activity(store, folder, st, image_jobs)
        step = st.get("step", 1)
        card = dict(id=st["id"], mode="remake", receivedFeedback="remake:"+st["id"] in received, code=_code(st), title=st.get("title", "未命名拉片"),
                    projectId=st.get("projectId"), projectName=st.get("projectName", "PUGGY ROOM"),
                    step=step, stepLabel=STEP_LABELS.get(step, f"第 {step} 步"),
                    segmentCount=len(st.get("segments", [])), duration=st.get("video", {}).get("duration", 0),
                    createdAt=st.get("createdAt") or 0, updatedAt=st.get("updatedAt"), archived=hidden,
                    running=bool(label), runningLabel=label, finished=_finished(st))
        if updated is not None:
            card["runningUpdatedAt"] = updated
        rows.append((folder.stat().st_mtime if not include_archived else 0, card))
    # Preserve the sidebar's recent order. The project page has an explicit sort.
    if not include_archived:
        rows.sort(key=lambda item: item[0], reverse=True)
    return [card for _, card in rows]


def page(store, project_id, page, page_size, search, status, sort):
    from .episodepage import code_key, matches, validate
    validate(page, page_size, search, status, sort)
    if not project_id:
        raise Rejected("请选择拉片所属项目")
    counts = dict(all=0, producing=0, finished=0, archived=0)
    rows = []
    for card in cards(store, project_id, include_archived=True):
        bucket = "archived" if card["archived"] else "finished" if card["finished"] else "producing"
        counts[bucket] += 1
        if not card["archived"]:
            counts["all"] += 1
        if (status == bucket or (status == "all" and not card["archived"])) and matches(
                card["code"], card["title"], search.strip()):
            rows.append(card)
    by_number = sort.startswith("code_")
    rows.sort(key=lambda c: (code_key(c["code"]) if by_number else c["createdAt"], c["id"]),
              reverse=sort in ("newest", "code_desc"))
    total = len(rows)
    page = min(page, max(1, (total + page_size - 1) // page_size))
    start = (page - 1) * page_size
    return dict(sessions=rows[start:start+page_size], counts=counts, total=total, page=page)


def set_archived(store, project_id, ids, archived):
    if not project_id or not ids or type(archived) is not bool:
        raise Rejected("请选择同一项目需要归档或恢复的拉片")
    selected = set(ids)
    with catalog_lock(store):
        image_jobs = _image_jobs(store) if archived else set()
        for sid in selected:
            path = store._state_path(sid)
            if not path.is_file():
                raise Rejected("未找到该拉片任务")
            state = json.loads(path.read_bytes())
            if state.get("id") != sid or state.get("projectId") != project_id:
                raise Rejected("只能操作本项目的拉片")
            if archived:
                label, _ = _activity(store, path.parent, state, image_jobs)
                if label or _other_work(path.parent):
                    raise Rejected(f"{_code(state) or '该拉片'} 正在运行，请结束后再归档")
        before = _archived(store)
        after = before | selected if archived else before - selected
        if after != before:
            write_atomic(store.root / "archived.json", canonical(sorted(after)))
    return dict(archived=archived, count=len(selected))
