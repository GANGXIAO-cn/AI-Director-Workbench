"""Source-relative scopes on the frozen generation cut and its rendered clock."""
from .generationids import check_cuts

EFFECTS = ("cutaways", "reframes", "events", "musicBreaks")


def validate_windows(op):
    rows = op["sourceWindows"]
    if op.get("action") not in ("replan", "source_db") or not isinstance(rows, list) or not rows:
        raise ValueError("原拍摄段范围需要对应的剪辑或原声操作")
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"segment", "source", "startMs", "endMs"}
                or row["segment"] != op.get("segment") or not isinstance(row["source"], str) or not row["source"]
                or any(type(row[k]) is not int for k in ("startMs", "endMs"))
                or not 0 <= row["startMs"] < row["endMs"]):
            raise ValueError("原拍摄段与本次操作的生成段或时间范围不符")


def _inside(row, windows):
    sid = row["segment"]
    intervals = sorted((w["startMs"]/1000, w["endMs"]/1000) for w in windows if w["segment"] == sid)
    if not intervals:
        return True
    if "second" in row:
        return any(a <= row["second"] < b for a, b in intervals)
    start, end = row["start"], row["end"]
    for left, right in intervals:
        if left <= start < right:
            if end <= right:
                return True
            start = right
    return False


def inherit_effects(before, after, windows, source_ids):
    """An omission can only remove an effect wholly inside the authorized interval."""
    for field in EFFECTS:
        locked = [r for r in before.get(field, []) if not _inside(r, windows)]
        changes = []
        for row in after.get(field, []):
            if _inside(row, windows):
                changes.append(row)
            elif row not in locked:
                raise ValueError(field + " 修改超出点名原拍摄段的时间范围")
        if field in after or locked:
            after[field] = sorted(locked + changes,
                                  key=lambda r: (source_ids.index(r["segment"]), r.get("start", r.get("second"))))


def check_plan(before, after, windows, targets=None):
    check_cuts(before, after, windows)
    if targets:
        for field in ("cuts", *EFFECTS):
            if ([r for r in before.get(field, []) if r["segment"] not in targets] !=
                    [r for r in after.get(field, []) if r["segment"] not in targets]):
                raise ValueError("未点名片段不应发生变化：" + field)
    for field in EFFECTS:
        def protected(plan):
            return [r for r in plan.get(field, []) if not _inside(r, windows)]
        if protected(before) != protected(after):
            raise ValueError("剪辑表中未点名的画面或声音窗口发生变化：" + field)


def set_gain(clip, op):
    """Last explicit gain wins for the same source. A whole-segment edit supersedes its parts."""
    if not op.get("sourceWindows"):
        clip["source_db"] = op["value"]
        clip.pop("sourceGainWindows", None)
        return
    selected = {w["source"]: dict(w, db=op["value"]) for w in op["sourceWindows"]}
    kept = [w for w in clip.get("sourceGainWindows", []) if w["source"] not in selected]
    rows = sorted(kept + list(selected.values()), key=lambda w: w["startMs"])
    if any(a["endMs"] > b["startMs"] for a, b in zip(rows, rows[1:])):
        raise ValueError("原声调整对应的原拍摄段重叠，无法按本版时间线执行")
    clip["sourceGainWindows"] = rows


def remix_gains(inputs, timeline, edit, segments, ops):
    """Project source milliseconds through actual, possibly trimmed and retimed, rendered cuts."""
    gains = dict(timeline.get("sourceGainOverrides", {}))
    partial = dict(timeline.get("sourceWindowOverrides", {}))
    for op in ops:
        if op["action"] != "source_db":
            continue
        sid = op["segment"]
        state = dict(sourceGainWindows=partial.get(sid, []))
        set_gain(state, op)
        if "sourceGainWindows" in state:
            partial[sid] = state["sourceGainWindows"]
        else:
            gains[sid] = state["source_db"]
            partial.pop(sid, None)
    offsets = {}
    if segments and (partial or any(c.get("sourceGainWindows") for c in edit["clips"])):
        offsets = {clip["segment"]: row["rough_t0"]
                   for clip, row in zip(inputs["clips"], segments, strict=True)}
    intervals = []
    pending = {(sid, w["source"]) for sid, rows in partial.items() for w in rows}
    for clip, cut in zip(edit["clips"], timeline["clips"], strict=True):
        sid, base = clip["segment"], clip.get("source_db", 0)
        if sid not in gains and sid not in partial:
            continue
        old, new = clip.get("sourceGainWindows", []), partial.get(sid, [])
        if not old and not new:
            intervals.append(dict(start=cut["out0"], end=cut["out1"], db=gains[sid]-base))
            continue
        if sid not in offsets or "src0" not in cut or "src1" not in cut:
            raise ValueError("缺少已交片的原片时间记录，不能扩大原声调整范围")
        a, b = cut["src0"]-offsets[sid], cut["src1"]-offsets[sid]
        speed = (cut.get("fx") or {}).get("speed", clip.get("speed", 1))
        def output(t):
            if t == b:
                return cut["out1"]
            return min(cut["out1"], cut["out0"]+(t-a)/speed)
        points = sorted({a, b} | {w[k]/1000 for w in old+new for k in ("startMs", "endMs") if a < w[k]/1000 < b})
        for start, end in zip(points, points[1:]):
            middle = (start+end)*500
            original = next((w["db"] for w in old if w["startMs"] <= middle < w["endMs"]), base)
            target = gains.get(sid, original)
            for w in new:
                if w["startMs"] <= middle < w["endMs"]:
                    pending.discard((sid, w["source"]))
                    target = w["db"]
            if original != target and output(start) < output(end):
                intervals.append(dict(start=output(start), end=output(end), db=target-original))
    if pending:
        raise ValueError("点名的原拍摄段在本版成片中没有保留声音区间")
    updated = dict(timeline, sourceGainOverrides=gains)
    if partial:
        updated["sourceWindowOverrides"] = partial
    else:
        updated.pop("sourceWindowOverrides", None)
    return updated, intervals
