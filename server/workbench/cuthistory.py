"""Read-only playback of complete cuts, independent of temporary and final names."""
import re
import shutil

from .storage import canonical, file_sha256, write_atomic
from .finecutmedia import WORK, RECIPE, read

ARCHIVE = "剪辑历史"
INDEX = "版本.json"


def _safe(folder, path):
    return path.is_file() and path.resolve() == path.absolute() and path.is_relative_to(folder)


def _index(folder):
    path = folder/ARCHIVE/INDEX
    return read(path) if _safe(folder, path) else []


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


def save(folder, movie, state="待核验", note="", *, digest=None):
    """Called under the delivery lock. Renderers may rewrite their output in place."""
    archive = folder/ARCHIVE
    if archive.resolve() != archive.absolute() or not _safe(folder, movie):
        raise ValueError("精剪历史目录或来源文件异常")
    digest = digest or file_sha256(movie)
    rows = _index(folder)
    row = next((r for r in rows if r["id"] == digest), None)
    target = archive/(digest+".mp4")
    if not _safe(folder, target):
        archive.mkdir(exist_ok=True)
        temp = archive/".saving"
        if temp.is_symlink() or target.is_symlink():
            raise ValueError("精剪历史文件路径异常")
        shutil.copyfile(movie, temp)
        if file_sha256(temp) != digest:
            raise ValueError("精剪历史与出片记录不一致")
        temp.replace(target)
    if row is None:
        row = dict(id=digest, at=movie.stat().st_mtime, state=state, note=note)
        rows.append(row)
    elif state == "待核验" or row["state"] == "已交片" and state != "已交片":
        return
    else:
        row.update(state=state, note=note or row["note"])
    write_atomic(archive/INDEX, canonical(rows))


def preserve_existing(folder):
    """Protect verified pre-upgrade outputs before rotation, re-render or cleanup."""
    known = {row["id"] for row in _index(folder)}
    receipt = folder/"render.json"
    prior = read(receipt) if _safe(folder, receipt) else {}
    for digest, path, state, _ in _legacy(folder):
        if digest not in known and _safe(folder, path) and file_sha256(path) == digest:
            note = prior.get("error") if state == "待核验" else ""
            save(folder, path, state, note or "", digest=digest)
            known.add(digest)
    final = folder/"final.mp4"
    if prior.get("published") and _safe(folder, final) and not (folder/WORK/RECIPE).is_file():
        digest = file_sha256(final)
        if digest not in known:
            save(folder, final, "已交片", note_for(prior.get("finalReview")), digest=digest)


def listing(folder, cut):
    rows = _index(folder)
    known = set()
    for row in rows:
        known.add(row["id"])
        row["available"] = _safe(folder, folder/ARCHIVE/(row["id"]+".mp4"))
    for digest, path, state, at in _legacy(folder):
        if digest not in known:
            rows.append(dict(id=digest, at=at, state=state, available=_safe(folder, path),
                             note=(cut.get("error") or "") if state=="待核验" else ""))
            known.add(digest)
    return sorted(rows, key=lambda row: row["at"], reverse=True)


def playback(folder, digest):
    if not re.fullmatch("[a-f0-9]{64}", digest):
        return None
    path = folder/ARCHIVE/(digest+".mp4")
    if _safe(folder, path) and any(row["id"] == digest for row in _index(folder)):
        return path
    for key, movie, _, _ in _legacy(folder):
        if key == digest and _safe(folder, movie) and file_sha256(movie) == key:
            return movie
    return None
