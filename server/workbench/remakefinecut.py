"""Release rendered intermediates after a verified remake has been saved."""

import logging
from pathlib import Path

from . import finecutmedia as media
from .errors import Rejected
from .storage import canonical, write_atomic


def begin(folder):
    work = folder / media.REMAKE_WORK
    ledger = work / media.LEDGER
    if work.resolve() != work.absolute() or ledger.is_symlink():
        raise Rejected("拉片精剪临时目录位置异常")
    media.start(work)
    record = media.read(ledger)
    if record.pop("published", None):
        write_atomic(ledger, canonical(record))
    return work


def record_publication(work, candidate, rendered_at):
    ledger = work / media.LEDGER
    record = media.read(ledger)
    record["published"] = dict(renderedAt=rendered_at, stamp=media.stamp(candidate))
    write_atomic(ledger, canonical(record))


def maintain(data_root):
    root = Path(data_root) / "remake_sessions"
    for ledger in root.glob(f"*/finecut/{media.REMAKE_WORK}/{media.LEDGER}"):
        folder = ledger.parent.parent
        if ledger.resolve() != ledger.absolute():
            continue
        try:
            record = media.read(ledger)
            if not record.get("published") or not record.get("files"):
                continue
            with media.exclusive(folder) as acquired:
                if not acquired:
                    continue
                _release_published(folder, ledger)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logging.getLogger(__name__).exception("拉片精剪临时文件留待下次检查 %s", folder.parent.name)


def _release_published(folder, ledger):
    published = media.read(ledger).get("published")
    if not published:
        return
    session = folder.parent
    final = (folder / f"{session.name}_成片.mp4").absolute()
    if final.is_symlink() or not final.is_file() or media.stamp(final) != published["stamp"]:
        return
    state = media.read(session / "state.json")
    finecut = state.get("finecut", {})
    if (state.get("id") == session.name and finecut.get("renderedAt") == published["renderedAt"]
            and Path(finecut.get("outputVideo") or "").absolute() == final
            and finecut.get("renderClips")):
        media.release(folder.absolute(), work_name=media.REMAKE_WORK)
