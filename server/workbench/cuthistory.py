"""Permanent movie history, independent of temporary and final names."""
from functools import lru_cache
import re
import shutil

from .storage import canonical, file_sha256, sha256_bytes, write_atomic
from .finecutmedia import WORK, RECIPE, read

ARCHIVE = "剪辑历史"
INDEX = "版本.json"


def _safe(folder, path):
    return path.is_file() and path.resolve() == path.absolute() and path.is_relative_to(folder)


def _index(folder):
    path = folder/ARCHIVE/INDEX
    return read(path) if _safe(folder, path) else []


@lru_cache(maxsize=512)
def _playback_digest(path, identity):
    # Status polling should not re-read every movie unless its file identity changes.
    return file_sha256(path)


def _matches(folder, path, digest):
    if not _safe(folder, path):
        return False
    stat = path.stat()
    identity = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    return _playback_digest(path, identity) == digest


def archived(folder, digest):
    """Recheck the actual bytes before releasing a working copy, even on an index hit."""
    path = folder / ARCHIVE / (digest + ".mp4")
    return (any(row["id"] == digest for row in _index(folder))
            and _safe(folder, path) and file_sha256(path) == digest)


class ArchiveConflict(ValueError):
    """An existing file does not match the movie stored under its name."""


def _lock_record(folder, path, record):
    """Writers hold the episode lock. A retry may reuse a record but never replace it."""
    if not path.is_relative_to(folder / ARCHIVE) or path.resolve() != path.absolute():
        raise ArchiveConflict("剪辑历史记录路径异常")
    if path.exists():
        if not _safe(folder, path) or read(path) != record:
            raise ArchiveConflict("已有剪辑历史记录与本版不一致，已保留原件")
        return
    write_atomic(path, canonical(record))


def lock_plan(folder, stamp, revision, number, plan, changes):
    # A complete editing plan can exist before an encoder succeeds.
    path = folder / ARCHIVE / "剪辑稿" / (stamp + ".json")
    if _safe(folder, path):
        # Undoing a director edit can register this plan again at a different
        # ordinal. The generic renderer also excludes its prose reply from the ID.
        first = read(path)
        def effective(value):
            return value["edits"] if "edits" in value else value
        if first["changes"] == changes and effective(first["plan"]) == effective(plan):
            return
    record = dict(revision=revision, number=number, plan=plan, changes=changes)
    _lock_record(folder, path, record)


def lock_movie(folder, digest, stamp, timeline, edit):
    """Several different editing plans can produce the same movie bytes."""
    path = folder / ARCHIVE / digest / (stamp + ".json")
    # Publication changes the output path, never the cuts or audio.
    timing = {k: v for k, v in timeline.items() if k != "outputs"}
    record = dict(video=digest, plan=stamp, timeline=timing, edit=edit)
    _lock_record(folder, path, record)


def plan_at_limit(folder, stamp, stamp_for, *alternatives):
    """A pending writer reply may already be newer than the last accepted plan."""
    path = folder / ARCHIVE / "剪辑稿" / (stamp + ".json")
    saved = read(path)["plan"] if _safe(folder, path) else None
    for plan in (saved, *alternatives):
        if plan and stamp_for(plan) == stamp:
            return plan
    raise ArchiveConflict("缺少与最后一份有效剪辑稿对应的原稿，已保留原记录")


def reconcile_reviewed_plans(work, revision, stamp, digest):
    """Older receipts kept only the latest plan/movie pair. Never infer a duplicate
    from the counts alone: a failed encode or an interrupted review also leaves a gap.
    """
    from .effectiveversions import cut_ledger
    from .production_steps import read_step
    ledger = cut_ledger(work, revision)
    plans, movies = ledger["plan"], ledger["movie"]
    if (not movies or len(plans) <= len(movies) or "pictureKeys" in ledger or "planAliases" in ledger
            or plans[-1] != stamp or movies[-1] != digest):
        return
    folder = work.parent
    messages = work / "expert-plan.messages.json"
    receipt = work / "待核验成片.json"
    if not _safe(folder, messages) or not _safe(folder, receipt):
        return
    encoded = read(receipt)
    if (encoded.get("plan") != stamp or encoded.get("sha256") != digest
            or not locked_cut(folder, digest, stamp)):
        return

    # A completed review starts only after the movie passed decoding and was
    # registered. A technical retry of the review is not a new encode.
    steps = read_step(folder).get("history", [])
    windows = []
    for index, step in enumerate(steps):
        if step["label"] != "工作台正在编码成片":
            continue
        if (not index or index + 1 >= len(steps) or steps[index-1]["label"] != "写稿 AI 正在拟剪辑表"
                or steps[index+1]["label"] != "独立评审正在看成片画面"):
            return
        windows.append((steps[index-1]["since"], step["since"], steps[index+1]["since"]))
    replies = sorted(float(t) for t in read(messages))
    if (len(windows) != len(plans) or len(replies) != len(plans)
            or not all(start <= at <= encode for at, (start, encode, _) in zip(replies, windows))):
        return
    rows = _index(folder)
    if [row["id"] for row in rows] != movies:
        return
    # The index timestamps the first copy of each distinct movie. A reviewed
    # repeat is unambiguous only while exactly one such movie existed.
    seen, aliases = [], {}
    for plan, (_, encode, review) in zip(plans, windows):
        new = [row["id"] for row in rows if encode <= row["at"] <= review]
        if len(new) == 1:
            seen.append(new[0])
        elif not new and len(seen) == 1:
            aliases[plan] = plans[0]
        else:
            return
    if seen != movies or not aliases or not all(archived(folder, movie) for movie in movies):
        return
    ledger.update(plan=[p for p in plans if p not in aliases], planAliases=aliases,
                  originalPlans=plans, sharedMovie=movies[0])
    write_atomic(work / "effective-cuts.json", canonical(ledger))


def locked_cut(folder, digest, stamp):
    if not all(isinstance(k, str) and re.fullmatch("[a-f0-9]{64}", k) for k in (digest, stamp)):
        return
    archive = folder / ARCHIVE
    path = archive / digest / (stamp + ".json")
    if not _safe(folder, path):
        return
    record = read(path)
    plan_path = archive / "剪辑稿" / (stamp + ".json")
    if record["video"] != digest or record["plan"] != stamp or not _safe(folder, plan_path):
        raise ArchiveConflict("成片与锁定的剪辑稿不对应")
    return dict(record, manuscript=read(plan_path))


def record_review(folder, digest, stamp, state, review):
    record = dict(video=digest, plan=stamp, state=state, review=review)
    key = sha256_bytes(canonical(record))
    _lock_record(folder, folder / ARCHIVE / digest / "审核" / (key + ".json"), record)


def record_publication(folder, digest, recipe, status):
    record = dict(video=digest, recipe=recipe, review=status.get("finalReview"), remix=status.get("audioRemix"))
    key = sha256_bytes(canonical(record))
    _lock_record(folder, folder / ARCHIVE / digest / "交片" / (key + ".json"), record)


def preserve_publication(folder, movie, recipe):
    """Keep pre-upgrade recipes before either comparison slot is reused."""
    digest = recipe["movieSha256"]
    if not _matches(folder, movie, digest):
        raise ArchiveConflict("成片与原交片记录不一致，已保留原件")
    save(folder, movie, "已交片", digest=digest)
    if "timeline" not in recipe:
        return
    records = folder / ARCHIVE / digest / "交片"
    if any(_safe(folder, p) and read(p)["recipe"] == recipe for p in records.glob("*.json")):
        return
    status = folder / "render.json"
    prior = read(status) if _safe(folder, status) else {}
    if not prior.get("published") or prior["published"] != recipe.get("revision"):
        prior = {}
    record_publication(folder, digest, recipe, prior)


def lock_candidate(work, digest, stamp):
    edit = work / "edit.json"
    lock_movie(work.parent, digest, stamp, read(work / "timeline.json"), read(edit) if edit.is_file() else None)


def preserve_reviewed_cut(work, retry, stamp, revision, changes):
    """Recover a legacy binding only if the handoff, registered plan and movie agree."""
    receipt = work / "待核验成片.json"
    ledger_path = work / "effective-cuts.json"
    if not receipt.is_file() or not ledger_path.is_file():
        return
    encoded = read(receipt)
    digest = retry["reviewedVideo"]
    if stamp != encoded.get("plan") or digest != encoded.get("sha256") or locked_cut(work.parent, digest, stamp):
        return
    ledger = read(ledger_path)
    movie = work / encoded["file"]
    if (ledger.get("revision") != revision or stamp not in ledger["plan"] or digest not in ledger["movie"]
            or not _matches(work, movie, digest)
            or read(work / "timeline.json")["clips"] != retry["reviewedTimeline"]):
        return
    number = ledger["plan"].index(stamp) + 1
    lock_plan(work.parent, stamp, revision, number, retry["reviewedPlan"], changes)
    decision = dict(action="revise", reason=retry["验收意见"], revisions=retry.get("revisions"))
    save(work.parent, movie, "需返修", retry["验收意见"], digest=digest, plan_id=stamp,
         review=dict(review=retry.get("independentReview"), decision=decision))
    lock_candidate(work, digest, stamp)


def _legacy(folder):
    work = folder/WORK
    for receipt, movie, key, state in (
        (work/"上一版记录.json", folder/"上一版成片.mp4", "movieSha256", "已交片"),
        (work/RECIPE, folder/"final.mp4", "movieSha256", "已交片"),
        (work/"待核验成片.json", None, "sha256", "待核验"),
        (folder/"encoded.json", folder/"rendering.mp4", "sha256", "待核验"),
    ):
        if not _safe(folder, receipt):
            continue
        info = read(receipt)
        digest = info.get(key, "")
        if not re.fullmatch("[a-f0-9]{64}", digest):
            continue
        if movie is None:
            name = info.get("file")
            if name not in ("待核验/本集_精剪_BGM.mp4", "待核验/本集_精剪_原声.mp4"):
                continue
            movie = work/name
        yield digest, movie, state, receipt.stat().st_mtime


def note_for(finding):
    if not isinstance(finding, dict):
        return str(finding or "")
    def reason(value):
        return value.get("reason") if isinstance(value, dict) else value
    return " · ".join(str(s) for s in (
        reason(finding.get("review")), reason(finding.get("decision")),
        finding.get("localAcceptance"), finding.get("audio")) if s)


def save(folder, movie, state="待核验", note="", *, digest=None, plan_id=None, review=None):
    """Called under the delivery lock. Renderers may rewrite their output in place."""
    archive = folder/ARCHIVE
    if archive.resolve() != archive.absolute() or not _safe(folder, movie):
        raise ValueError("精剪历史目录或来源文件异常")
    digest = digest or file_sha256(movie)
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("精剪成片校验值无效")
    rows = _index(folder)
    row = next((r for r in rows if r["id"] == digest), None)
    target = archive/(digest+".mp4")
    if target.is_symlink() or (target.exists() and not _matches(folder, target, digest)):
        raise ArchiveConflict("剪辑历史文件与原版不符，已保留工作副本")
    if not target.exists():
        archive.mkdir(exist_ok=True)
        temp = archive/".saving"
        if temp.is_symlink() or target.is_symlink():
            raise ValueError("精剪历史文件路径异常")
        shutil.copyfile(movie, temp)
        if file_sha256(temp) != digest:
            raise ValueError("精剪历史与出片记录不一致")
        temp.replace(target)
    if review is not None or (note and (not row or note != row["note"])):
        record_review(folder, digest, plan_id, state, review if review is not None else note)
    if row is None:
        row = dict(id=digest, at=movie.stat().st_mtime, state=state, note=note)
        rows.append(row)
    elif (state == "待核验" or row["state"] == "已交片" and state != "已交片"
          or row["state"] == state and (not note or row["note"] == note)):
        return
    else:
        row.update(state=state, note=note or row["note"])
    write_atomic(archive/INDEX, canonical(rows))


def preserve_existing(folder):
    """Protect verified pre-upgrade outputs before rotation, re-render or cleanup."""
    known = {row["id"] for row in _index(folder)
             if _matches(folder, folder/ARCHIVE/(row["id"]+".mp4"), row["id"])}
    receipt = folder/"render.json"
    prior = read(receipt) if _safe(folder, receipt) else {}
    for digest, path, state, _ in _legacy(folder):
        if digest not in known and _safe(folder, path) and file_sha256(path) == digest:
            note = prior.get("error") if state == "待核验" else ""
            save(folder, path, state, note or "", digest=digest)
            known.add(digest)
    final = folder/"final.mp4"
    recipe_path = folder/WORK/RECIPE
    if _safe(folder, recipe_path):
        recipe = read(recipe_path)
        if recipe.get("movieSha256") and _matches(folder, final, recipe["movieSha256"]):
            preserve_publication(folder, final, recipe)
    elif prior.get("published") and _safe(folder, final) and not recipe_path.is_file():
        digest = file_sha256(final)
        if digest not in known:
            save(folder, final, "已交片", note_for(prior.get("finalReview")), digest=digest)


def listing(folder, cut):
    rows = _index(folder)
    known = {row["id"]: row for row in rows}
    for row in rows:
        row["available"] = _matches(folder, folder/ARCHIVE/(row["id"]+".mp4"), row["id"])
    for digest, path, state, at in _legacy(folder):
        if digest not in known:
            known[digest] = dict(id=digest, at=at, state=state, available=False,
                                 note=(cut.get("error") or "") if state=="待核验" else "")
            rows.append(known[digest])
        if not known[digest]["available"]:
            known[digest]["available"] = _matches(folder, path, digest)
    return sorted(rows, key=lambda row: row["at"], reverse=True)


def playback(folder, digest):
    if not re.fullmatch("[a-f0-9]{64}", digest):
        return None
    path = folder/ARCHIVE/(digest+".mp4")
    if _matches(folder, path, digest) and any(row["id"] == digest for row in _index(folder)):
        return path
    for key, movie, _, _ in _legacy(folder):
        if key == digest and _safe(folder, movie) and file_sha256(movie) == key:
            return movie
    return None
