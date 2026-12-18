"""Project only the inputs actually used by this take into the expert's review."""
import json
from pathlib import Path

from . import h3rework, videoformats
from .storage import file_sha256


def prompt_from_receipt(receipt):
    # The workflow text node wins over any separately saved manuscript.
    nodes = [n.get("fieldValue") for n in receipt.get("nodeInfoList", [])
             if str(n.get("nodeId")) == "263" and n.get("fieldName") == "text"]
    if nodes:
        return nodes[0] if len(nodes) == 1 and isinstance(nodes[0], str) else ""
    text = receipt.get("prompt")
    return text if isinstance(text, str) else ""


def window_index(prompt, windows):
    try:
        mapping = h3rework.shot_window_mapping(prompt, windows)
    except ValueError:
        # Historical formats sometimes have no unambiguous shot boundaries.
        mapping = {}
    return [dict(window=i, **({"promptShot": mapping[i]} if i in mapping else {}),
                 **{k:w[k] for k in ("id","order","duration_ms","continuation","attention","dialogueCues","dialogue") if w.get(k)})
            for i,w in enumerate(windows, 1)]


def _changes(before, after):
    def passages(text):
        return {n:text[a:b].strip() for n,(a,b) in h3rework.shot_ranges(text).items()}
    try:
        old, new = passages(before), passages(after)
    except ValueError:
        return []
    return [dict(promptShot=n, before=line, after=new[n]) for n,line in old.items()
            if n in new and line != new[n]]


def history(out, number, prompt):
    """Compare consecutive submitted takes, never unsubmitted drafts or other segments."""
    history = []
    for n in reversed(range(number or 0)):
        folder = out.parent / f"round-{n}"
        trial = folder / "trial.json"
        if not trial.is_file():
            break
        receipt = json.loads(trial.read_bytes())
        before = prompt_from_receipt(receipt)
        if not before or not receipt.get("task"):
            break
        path = folder / "expert/visual-review.json"
        review = json.loads(path.read_bytes()) if path.is_file() else {}
        if review.get("evidence", {}).get("sha256") not in (None, receipt.get("sha256")):
            break
        decision = review.get("visualReview") or {}
        history.append(dict(round=n, changesToNextTake=_changes(before, prompt),
                            **{k:decision[k] for k in ("reason","affectedShots","localChange","diagnosis") if decision.get(k)}))
        prompt = before
    return history[::-1]


def _slots(receipt, assets):
    groups = receipt.get("references")
    if isinstance(groups, dict):
        for kind in ("image", "video", "audio"):
            for slot,digest in enumerate(groups.get(kind, []),1):
                yield kind, slot, digest
        return
    # The H3 graph writes media fields in actual upload order. Never expose handles.
    counts = dict(image=0, video=0, audio=0)
    files = receipt.get("files") or {}
    for node in receipt.get("nodeInfoList", []):
        kind = node.get("fieldName")
        if kind not in counts or not node.get("fieldValue"):
            continue
        counts[kind] += 1
        matches = {assets.get(aid, {}).get("sha256", aid) for aid,handle in files.items()
                   if handle == node["fieldValue"]}
        yield kind, counts[kind], next(iter(matches)) if len(matches)==1 else None


def references(root, manifest, episode, receipt, prompt, continuity, source_images, with_images):
    from .videosegment import packager
    assets = {a["id"]:a for a in episode.get("assets", [])}
    by_hash = {(a["type"], a["sha256"]):a for a in assets.values()}
    bound = {b["slot"]:b for b in continuity or [] if b.get("imageHash")}
    paths, refs = [], []
    project = None
    for kind,slot,digest in _slots(receipt, assets):
        name = kind.title()
        label = f"{name} {slot}" if prompt.startswith(videoformats.HAPPY_HEADER) else (
            f"<{'Picture' if kind=='image' else name} {slot}>")
        ref = dict(label=label, kind=kind)
        refs.append(ref)
        binding = bound.get(slot) if kind == "image" else None
        asset = by_hash.get((kind,digest))
        path = None
        if binding and binding["imageHash"] == digest:
            ref.update(source=binding["source"], seconds=binding["seconds"], purpose=binding["note"])
            if with_images:
                folders = {Path(p).parents[2] for p in source_images if Path(p).parent.name == "work"
                           and Path(p).parent.parent.name == "expert"}
                path = next((p for d in folders for p in d.glob("state-frame-*.png")
                             if file_sha256(p) == digest), None)
        elif asset:
            ref["name"] = Path(asset["path"]).name
            if kind == "image" and with_images:
                if project is None:
                    if file_sha256(root/"episode.json") != manifest["files"]["episode.json"]:
                        raise ValueError("审片参考素材清单与交付版本不同")
                    project = packager.load_project(str(root/"00_图文对照.html"))
                path, _ = packager.read_asset(project, asset)
        if path:
            paths.append(path)
            ref["attachment"] = len(paths)
        else:
            ref["attachment"] = None
    return refs, paths
