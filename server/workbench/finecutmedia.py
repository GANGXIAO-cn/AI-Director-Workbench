"""Per-delivery receipts for generated media. Legacy directories are never enrolled."""
import fcntl
import json
import logging
import os
import re
from contextlib import contextmanager
from pathlib import Path
from contextvars import ContextVar

active_work = ContextVar("finecut_media_work", default=None)
operation_fd = ContextVar("finecut_operation_fd", default=None)

from .storage import canonical, file_sha256, write_atomic

LEDGER = "临时媒体清单.json"
RECIPE = "成片配方.json"
PENDING = "待交片.json"
WORK = "精剪过程"
REMAKE_WORK = "渲染临时"
REMAKE_FILES = frozenset(("cut_raw.mov", "cut_sub.mov", "main_mixed.mp4", "with_outro.mp4"))
MOVIE_COPIES = (
    "待核验/本集_精剪_BGM.mp4", "待核验/本集_精剪_原声.mp4", "音轨修复/remixed.mp4",
)
FIXED = (
    "source.mp4", "cut_raw.mov", "qa_timeline.png", "qa_cuts.jpg", "体检/dup_pairs.jpg",
    *MOVIE_COPIES,
    *(prefix + filename for prefix in ("", "音轨修复/") for filename in
      ("master.wav", "premix.wav", "stems/dialog.wav", "stems/bgm.wav", "stems/sfx.wav")),
)
NUMBERED = {
    "clips": r"\d+\.mov", "体检": r"shots_\d+\.jpg", "反馈验收": r"\d+-(?:旧版|新版)\.jpg",
    "成片复核": r"frames-\d+\.jpg",
}


def read(path):
    return json.loads(path.read_bytes())


def start(work):
    try:
        work.mkdir()
    except FileExistsError:
        return
    folder = work.parent
    if not (folder/"final.mp4").exists():
        write_atomic(work/LEDGER, canonical(dict(delivery=folder.parent.name, files={})))


@contextmanager
def exclusive(folder, *, wait=False):
    with (folder/"精剪操作.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        token = operation_fd.set(lock.fileno())
        try:
            yield True
        finally:
            operation_fd.reset(token)


def allowed(rel, work_name=WORK):
    if work_name == REMAKE_WORK:
        return rel in REMAKE_FILES
    path = Path(rel)
    return rel in FIXED or bool(re.fullmatch(NUMBERED.get(str(path.parent), r"(?!)"), path.name))


def stamp(path):
    s = path.stat()
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


@contextmanager
def track(work):
    token = active_work.set(work if (work/LEDGER).is_file() else None)
    try:
        yield
    finally:
        active_work.reset(token)


@contextmanager
def generating(path, work=None):
    """Register this exact pathname at its producer. Never discover files by walking a directory."""
    work = work or active_work.get()
    path = Path(path).absolute()
    if not work:
        yield
        return
    work = Path(work).absolute()
    rel = path.relative_to(work).as_posix() if path.is_relative_to(work) else ""
    # The verified candidate waits for atomic publication one level above the media directory.
    if work.name == WORK and path == work.parent/"rendering.mp4":
        rel = "@candidate"
    if not (allowed(rel, work.name) or rel == "@candidate"):
        yield
        return
    if path.resolve() != path or work.resolve() != work:
        raise ValueError("精剪临时路径经过符号链接")
    ledger = work/LEDGER
    record = read(ledger)
    old = record["files"].get(rel)
    if path.exists():
        identity = stamp(path)
        if not old or (identity != old.get("stamp") and identity[:2] != old.get("writing")):
            raise ValueError("精剪输出位置已有其他文件，已保留原件：" + path.name)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb"):
            pass
    identity = stamp(path)[:2]
    record["files"][rel] = dict(writing=identity)
    write_atomic(ledger, canonical(record))
    try:
        yield
    finally:
        if path.is_file() and path.resolve() == path:
            record = read(ledger)
            record["files"][rel] = dict(stamp=stamp(path), sha256=file_sha256(path))
            write_atomic(ledger, canonical(record))


def release(folder, *, work_name=WORK):
    """Caller holds the delivery lock and has verified publication or explicit end."""
    work = folder/work_name
    ledger = work/LEDGER
    if not ledger.is_file() or work.resolve() != work.absolute() or ledger.is_symlink():
        return
    record = read(ledger)
    if record["delivery"] != folder.parent.name or not record["files"]:
        return
    remaining = dict(record["files"])
    freed = {}
    for rel, entry in record["files"].items():
        path = folder/"rendering.mp4" if rel == "@candidate" else work/rel
        tracked = allowed(rel, work_name) or (work_name == WORK and rel == "@candidate")
        if not tracked or path.resolve() != path:
            continue
        if path.is_file():
            identity = stamp(path)
            interrupted = identity[:2] == entry.get("writing")
            if not interrupted and identity != entry.get("stamp"):
                continue
            digest = file_sha256(path)
            if (not interrupted and digest != entry.get("sha256")) or stamp(path) != identity:
                continue
            if work_name == WORK and (rel == "@candidate" or rel in MOVIE_COPIES):
                from .cuthistory import archived
                if not archived(folder, digest) or stamp(path) != identity:
                    continue
            path.unlink()
            freed[rel] = dict(bytes=identity[2], sha256=digest)
        remaining.pop(rel)
    write_atomic(ledger, canonical(dict(record, files=remaining, lastReleased=freed)))


def finish_cleanup(folder):
    from .cuthistory import preserve_existing
    try:
        preserve_existing(folder)
        release(folder)
    except (OSError, ValueError, KeyError) as exc:
        logging.getLogger(__name__).warning("精剪已交付，临时文件留待下次核对 %s: %s", folder, exc)


def recipe(work):
    path = work/RECIPE
    return read(path) if path.is_file() else {}


def freeze(work, *, audio_only=False):
    from .cuthistory import locked_cut
    timeline = read(work/"timeline.json")
    prior = recipe(work) if audio_only else {}
    if prior:
        prior.pop("audioRemix", None)
        return dict(prior, timeline=timeline)
    encoded = work/"待核验成片.json"
    candidate = work.parent/"rendering.mp4"
    locked = None
    if encoded.is_file() and candidate.is_file():
        receipt = read(encoded)
        digest = file_sha256(candidate)
        if digest == receipt.get("sha256"):
            locked = locked_cut(work.parent, digest, receipt.get("plan"))
    if locked:
        # The writer may already have proposed a later, unrendered draft.
        plan = locked["manuscript"]["plan"]
        expert = read(work/"expert-plan.json") if (work/"expert-plan.json").is_file() else {}
        if expert.get("plan") != plan:
            expert = dict(plan=plan)
        timeline = dict(locked["timeline"], outputs=timeline.get("outputs", []))
        edit = locked["edit"]
    else:
        expert = read(work/"expert-plan.json")
        edit = read(work/"edit.json")
    dependencies = [item["file"] for item in timeline.get("sfx", [])]
    if timeline.get("outro"):
        dependencies.append(timeline["outro"])
    return dict(request=read(work/"request.json"), timeline=timeline, segments=read(work/"segments.json"),
                dry=read(work/"原声校验.json"), edit=edit, expert=expert,
                assets={name:file_sha256(Path(name)) for name in dependencies})


def remember_previous(folder, final, prior):
    """Rotate the comparison copy only after securing the previous movies."""
    if not prior:
        return
    from .cuthistory import preserve_publication
    digest = prior["movieSha256"]
    work = folder/WORK
    previous = folder/"上一版成片.mp4"
    saved_path = work/"上一版记录.json"
    saved = read(saved_path) if saved_path.is_file() else {}
    if previous.is_symlink() or final.is_symlink():
        raise ValueError("成片对比路径异常")
    if previous.exists() and file_sha256(previous) == digest:
        if saved.get("movieSha256") == digest:
            preserve_publication(folder, previous, saved)
        preserve_publication(folder, previous, prior)
        write_atomic(saved_path, canonical(prior))
        return
    if previous.exists():
        if file_sha256(previous) != saved.get("movieSha256"):
            raise ValueError("上一版位置已有其他文件，已保留")
        preserve_publication(folder, previous, saved)
    preserve_publication(folder, final, prior)
    link = folder/"正在保存上一版.mp4"
    if link.is_symlink() or (link.exists() and not os.path.samefile(link, final)):
        raise ValueError("上一版暂存位置已有其他文件，已保留")
    if not link.exists():
        os.link(final, link)
    os.replace(link, previous)
    write_atomic(saved_path, canonical(prior))


def close_comparison(folder):
    previous = folder/"上一版成片.mp4"
    saved = folder/WORK/"上一版记录.json"
    if (saved.is_file() and previous.is_file() and previous.resolve() == previous.absolute()
            and file_sha256(previous) == read(saved).get("movieSha256")):
        from .cuthistory import ArchiveConflict, archived, preserve_publication
        prior = read(saved)
        digest = prior["movieSha256"]
        try:
            preserve_publication(folder, previous, prior)
        except ArchiveConflict:
            return
        if archived(folder, digest) and file_sha256(previous) == digest:
            previous.unlink()


def stage_publication(folder, candidate, status, frozen):
    frozen = dict(frozen, revision=status["published"], movieSha256=file_sha256(candidate))
    handoff = folder/WORK/"局部返修交接.json"
    if handoff.is_file():
        frozen["localRevision"] = read(handoff)
    write_atomic(folder/PENDING, canonical(dict(candidate=str(candidate.relative_to(folder)),
                 sha256=frozen["movieSha256"], status=status, recipe=frozen,
                 prior=recipe(folder/WORK))))


def finish_publication(folder):
    """Replay the short interval between movie replacement and publishing its records."""
    path = folder/PENDING
    if not path.is_file():
        return False
    record = read(path)
    if not record:
        return False
    candidate = folder/record["candidate"]
    if candidate not in (folder/"rendering.mp4", folder/WORK/"音轨修复/remixed.mp4"):
        raise ValueError("精剪交片记录中的候选片路径不符")
    final = folder/"final.mp4"
    if candidate.is_file() and file_sha256(candidate) == record["sha256"]:
        from .cuthistory import preserve_existing
        preserve_existing(folder)
        remember_previous(folder, final, record.get("prior"))
        os.replace(candidate, final)
    elif not final.is_file() or file_sha256(final) != record["sha256"]:
        raise ValueError("精剪交片记录与成片不符")
    work = folder/WORK
    from .cuthistory import save, note_for, record_publication
    frozen = record["recipe"]
    save(folder, final, "已交片", note_for(record["status"].get("finalReview")), digest=record["sha256"])
    record_publication(folder, record["sha256"], frozen, record["status"])
    write_atomic(work/RECIPE, canonical(frozen))
    write_atomic(work/"timeline.json", canonical(frozen["timeline"]))
    if frozen.get("audioRemix"):
        write_atomic(work/"音轨修复/result.json", canonical(frozen["audioRemix"]))
    write_atomic(folder/"render.json", canonical(record["status"]))
    # The journal is a tiny status record, kept empty after a successful transaction.
    write_atomic(path, b"{}")
    return True
