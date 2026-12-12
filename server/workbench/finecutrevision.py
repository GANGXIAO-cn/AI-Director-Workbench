"""Local edits refer to the shots in the movie the expert actually reviewed."""
import json

from .filmedit import revision_hits
from .storage import canonical, sha256_bytes


def overlaps(a, b):
    return a["segment"] == b["segment"] and a["start"] < b["end"] and b["start"] < a["end"]


def selected_cuts(retry, previous=None):
    """Check each instruction independently. A real cut can open its opposite shot."""
    cuts = retry["reviewedPlan"]["cuts"]
    spans = [(c["segment"], t["out0"], t["out1"]) for c, t in
             zip(cuts, retry["reviewedTimeline"], strict=True)]
    items = retry.get("revisions") or [{"segment": sid} for sid in retry["targetSegments"]]
    selected = set()
    if previous:
        prior = previous["reviewedPlan"]["cuts"]
        prior_ids = previous.get("targetCuts") or selected_cuts(previous)
        # Trimming can move all output times. Match the original shots by source.
        anchors = {i for i, cut in enumerate(cuts) if any(overlaps(cut, prior[j]) for j in prior_ids)}
        original_segments = previous.get("originalSegments", previous["targetSegments"])

    for item in items:
        timed = revision_hits(item, spans)
        sid = item.get("segment")
        hits = set(timed)
        if sid and not any(spans[i][0] == sid for i in timed):
            named = {i for i, span in enumerate(spans) if span[0] == sid}
            # A segment-only follow-up can narrow an existing instruction, never unlock the entire segment.
            hits.update(named & anchors if previous and named & anchors else named)
        if previous:
            allowed = set(anchors)
            for left, right in zip(timed, timed[1:]):
                if spans[left][2] != spans[right][1] or spans[left][0] == spans[right][0]:
                    continue
                if any(i in anchors and spans[i][0] in original_segments for i in (left, right)):
                    allowed.update((left, right))
            if hits - allowed:
                raise ValueError("复核意见超出本次局部返修范围：" + retry["验收意见"])
        selected.update(hits)
    if not selected:
        raise ValueError("精剪返修意见没有对应的实剪镜头")
    return sorted(selected)


def belongs(row, cuts):
    if "second" in row:
        return any(c["segment"] == row["segment"] and c["start"] <= row["second"] < c["end"] for c in cuts)
    return any(overlaps(row, c) for c in cuts)


def merge_shots(plan, retry, source_ids):
    """Merge only open source shots. Keep actual beat-adjusted frames for all others."""
    baseline = retry["reviewedPlan"]
    indices = set(retry["targetCuts"])
    opened = [baseline["cuts"][i] for i in sorted(indices)]
    fixed = [(c, t) for i, (c, t) in enumerate(zip(baseline["cuts"], retry["reviewedTimeline"], strict=True))
             if i not in indices]
    proposed = [c for c in plan["cuts"] if belongs(c, opened)]
    if any(overlaps(c, other) for c in proposed for other, _ in fixed):
        raise ValueError("返修剪点侵入已锁定镜头，请只提交指定镜头内的改动")
    if plan["cuts"] and not proposed:
        raise ValueError("剪辑表中没有本次指定的镜头")

    def order(row):
        return source_ids.index(row["segment"]), row.get("start", row.get("second"))

    rows = fixed + [(c, None) for c in proposed]
    rows.sort(key=lambda pair: order(pair[0]))
    locks = {}
    for cut, rendered in rows:
        original = {k: rendered[k] for k in ("src0", "src1", "fx")} if rendered else None
        locks.setdefault(cut["segment"], []).append(original)
    plan["lockedClips"] = locks
    plan["cuts"] = [c for c, _ in rows]
    for field in ("events", "musicBreaks", "cutaways", "reframes"):
        kept = [r for r in baseline.get(field, []) if not belongs(r, opened)]
        patch = [r for r in plan.get(field, []) if belongs(r, proposed)]
        plan[field] = sorted(kept + patch, key=order)
    # If a shot was cut entirely, review the new join instead of reopening its segment.
    review = {i for i, (_, rendered) in enumerate(rows) if rendered is None}
    for cut in opened:
        if not belongs(cut, proposed):
            pos = sum(order(c) < order(cut) for c, _ in rows)
            review.update(i for i in (pos - 1, pos) if 0 <= i < len(rows))
    plan["reviewCuts"] = sorted(review)


def saved_local_decision(work, state, render_stamp):
    """Older builds could stop between saving a verdict and writing its handoff."""
    from .storage import file_sha256
    from .videoreview import finecut_decision_schema

    review = work / "成片复核"
    paths = [work / "expert-plan.json", work / "timeline.json", work / "待核验成片.json",
             review / "frames.json", review / "finecut_review.json", review / "finecut_decision.json",
             review / "finecut_decision-rule-input.json"]
    if not all(path.is_file() for path in paths):
        return
    expert, timeline, encoded, frames, independent, decision, request = (
        json.loads(path.read_bytes()) for path in paths)
    plan = expert["plan"]
    if plan == state["retry"]["reviewedPlan"] or decision["result"]["action"] != "revise":
        return
    if request["basis"] != decision["basis"] or encoded["plan"] != render_stamp(plan):
        return
    # The legacy prompt ended with a JSON pair: movie evidence and independent review.
    prompt = request["prompt"]
    start = prompt.rfind('[{"video":')
    if start < 0:
        return
    material, reviewed = json.loads(prompt[start:])
    context = material["context"]
    targets = state["retry"]["targetSegments"]
    local = [(c, t) for c, t in zip(plan["cuts"], timeline["clips"], strict=True) if c["segment"] in targets]
    windows = [dict(start=t["out0"], end=t["out1"]) for _, t in local]
    if (context.get("cutRevision") != state["revision"] or reviewed != independent["result"]
            or context.get("cuts") != [c for c, _ in local] or context.get("reviewWindows") != windows
            or frames.get("windows") != windows or frames["video"] != material["video"]
            or encoded["sha256"] != material["video"]):
        return
    movie = work / encoded["file"]
    if not movie.resolve().is_relative_to(work.resolve()) or not movie.is_file() or file_sha256(movie) != frames["video"]:
        return
    images = [review / name for name in frames["images"]]
    if not images or not all(p.is_file() for p in images):
        return
    schema = finecut_decision_schema(["adopt", "revise"], list(dict.fromkeys(c["segment"] for c, _ in local)))
    fingerprints = [file_sha256(p) for p in images]
    if not any(sha256_bytes(canonical([decision["selection"], prompt, schema, files])) == decision["basis"]
               for files in (fingerprints, [])):
        return
    return plan, decision["result"], reviewed, frames["video"]
