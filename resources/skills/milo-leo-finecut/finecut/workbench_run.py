"""Adapt adopted video segments and the editing expert's plan to the original skill."""
import json
import math
import sys
from pathlib import Path

from analyze import analyze
from assemble import assemble, sha256
from beats import beat_grid
from common import FPS, probe, set_frame
from qa import qa
from render import Timeline, fit_outro, mix, mux, outro_clip, render_video, save_timeline


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def prepare(work, request):
    rough = work / "source.mp4"
    bgm = request["bgm"]
    info = probe(request["clips"][0]["file"])
    width, height = (1920, 1080) if info["width"] > info["height"] else (1080, 1920)
    set_frame(width, height)
    include_outro = request.get("includeBrandOutro", True)
    write(work/"outro-duration.json", probe(fit_outro(outro_clip()))["duration"] if include_outro else 0)
    signature = [sha256(c["file"]) for c in request["clips"]]
    if signature != [c["sha256"] for c in request["clips"]] or sha256(bgm) != request["bgmSha256"]:
        raise ValueError("实际素材和本集采用的版本不同")
    stamp = [signature, request["bgmSha256"]]
    preserve_frame = request.get("preserveSourceFrame", False)
    if preserve_frame:
        stamp.append("preserveSourceFrame")
    receipt = work / "prepared.json"
    if receipt.exists() and read(receipt) == stamp and rough.exists():
        report = read(work / "体检/analysis.json")
        if report["source"] == str(rough) and sha256(rough) == report["source_fingerprint"]["sha256"]:
            return
    assemble([c["file"] for c in request["clips"]], str(rough), preserve_source_frame=preserve_frame)
    analyze(str(rough), str(work / "体检"))
    write(work / "bgm_beats.json", beat_grid(bgm))
    write(receipt, stamp)


def cutaway_frames(clip, source_map, edits):
    # Segment boundaries in the assembled rough are whole frames.
    first, stop = round(clip["start"]*FPS), round(clip["end"]*FPS)
    windows = []
    for edit in edits:
        if edit["segment"] != clip["segment"]:
            continue
        at, until = round(edit["start"]*FPS), round(edit["end"]*FPS)
        lo, hi = max(first, at), min(stop, until)
        if lo >= hi:
            continue
        source = source_map[edit["sourceSegment"]]
        src = round(source["rough_t0"]*FPS) + round(edit["sourceStart"]*FPS) + lo-at
        if src < round(source["rough_t0"]*FPS) or src+hi-lo > round(source["rough_t1"]*FPS):
            raise ValueError("替换镜头超出已采用原片的帧范围")
        windows.append(dict(first=lo-first, stop=hi-first, sourceFrame=src))
    return windows


def music_break_window(gap, clip, cut, offset):
    """Map source seconds to the rendered cut, including its frame-rounded endpoints."""
    def output_time(second):
        source = offset + second
        if source <= cut["src0"] or (second <= clip["start"] and round((offset + clip["start"])*FPS) == round(cut["src0"]*FPS)):
            return cut["out0"]
        if source >= cut["src1"] or (second >= clip["end"] and round((offset + clip["end"])*FPS) == round(cut["src1"]*FPS)):
            return cut["out1"]
        return min(cut["out1"], cut["out0"] + (source-cut["src0"])/clip["speed"])

    return output_time(gap["start"]), output_time(gap["end"])


def _burn_classic_captions(work, captions, src="cut_raw.mov", dst="cut_sub.mov"):
    """Burn classic bold yellow-with-black-stroke captions via render.caption_png."""
    import subprocess
    from common import frame, run as run_cmd
    from render import ENC, caption_png
    cap_dir = work / "_classic_caps"
    cap_dir.mkdir(exist_ok=True)
    inputs = ["-i", str(work / src)]
    filters = []
    prev = "[0:v]"
    for idx, c in enumerate(captions):
        png_path = str(cap_dir / f"c{idx:03d}.png")
        _, h = caption_png(str(c["text"]).upper(), png_path)
        inputs += ["-i", png_path]
        y = int(c.get("y", int(frame()[1] * 0.74))) - h // 2
        nxt = f"[v{idx}]"
        filters.append(f"{prev}[{idx + 1}:v]overlay=0:{y}:enable='between(t,{c['t0']:.3f},{c['t1']:.3f})'{nxt}")
        prev = nxt
    run_cmd(["ffmpeg", "-v", "error", "-y", *inputs,
             "-filter_complex", ";".join(filters),
             "-map", prev, "-map", "0:a", *ENC[:10], "-c:a", "copy", str(work / dst)])
    return dst


def _burn_optional_captions(work, request, plan, tl):
    """Burn brand large-font captions onto cut_raw.mov when captions are provided and not disabled."""
    style = str(plan.get("captionStyle") or request.get("captionStyle") or "brand").strip().lower()
    raw_caps = plan.get("captions") if plan.get("captions") is not None else request.get("captions")
    if style in ("off", "none", "disabled") or not raw_caps:
        return "cut_raw.mov"
    from common import frame
    w, h = frame()
    default_y = int(h * (0.24 if style == "ticket" else 0.74))
    normalized = []
    for item in raw_caps:
        if not isinstance(item, dict) or not str(item.get("text") or "").strip():
            continue
        t0 = max(0.0, float(item.get("t0", 0.0)))
        t1 = min(float(tl.total), float(item.get("t1", t0 + 1.5)))
        if t1 <= t0 + 0.05:
            continue
        entry = dict(t0=t0, t1=t1, text=str(item["text"]).strip(), y=int(item.get("y") or default_y))
        if item.get("x") is not None:
            entry["x"] = int(item["x"])
        if item.get("fx"):
            entry["fx"] = str(item["fx"])
        if item.get("kicker"):
            entry["kicker"] = str(item["kicker"])
        normalized.append(entry)
    if not normalized:
        return "cut_raw.mov"
    if style == "ticket":
        from ticket_captions import burn_ticket_captions
        burn_ticket_captions(str(work), normalized, src="cut_raw.mov", dst="cut_sub.mov")
    elif style == "classic":
        _burn_classic_captions(work, normalized, src="cut_raw.mov", dst="cut_sub.mov")
    else:
        from brand_captions import burn_brand_captions
        burn_brand_captions(str(work), normalized, src="cut_raw.mov", dst="cut_sub.mov")
    return "cut_sub.mov"


def finish(work, request, plan):
    rough = str(work / "source.mp4")
    mix_music = request.get("musicState") != "backup"
    segments = read(work / "segments.json")["segments"]
    grid = read(work / "bgm_beats.json")
    limits, edl, fixes, by_id = [], [], [], {}
    source_map = {c["segment"]:s for c,s in zip(request["clips"], segments, strict=True)}
    locked = {sid:iter(rows) for sid,rows in plan.get("lockedClips", {}).items()}
    for clip in plan["clips"]:
        source = source_map[clip["segment"]]
        start, end, offset = clip["start"], clip["end"], source["rough_t0"]
        if start < 0 or end - start < .08 or end > source["rough_t1"] - offset + .05:
            raise ValueError(f"{clip['segment']} 的剪点超出采用片长")
        a, b = offset + start, min(offset + end, source["rough_t1"])
        if request.get("preserveSourceFrame"):
            source_first = round(offset * FPS)
            a = (source_first + math.floor(start * FPS + .5)) / FPS
            b = (source_first + math.floor(end * FPS + .5)) / FPS
            if round(b * FPS) > round(source["rough_t1"] * FPS):
                raise ValueError(f"{clip['segment']} 的原出点未完整保留")
        fx = {"speed":clip["speed"]} if clip["speed"] != 1 else None
        windows = []
        for win in plan.get("reframes", []):
            if win["segment"] != clip["segment"] or win["end"] <= start or win["start"] >= end:
                continue
            first = round((offset+max(start,win["start"]))*FPS) - round(a*FPS)
            stop = round((offset+min(end,win["end"]))*FPS) - round(a*FPS)
            if stop > first:
                windows.append(dict(first=first, stop=stop, zoom=win["zoom"], x=win["x"], y=win["y"]))
        if windows:
            fx = dict(fx or {}, reframes=windows)
        cutaways = cutaway_frames(clip, source_map, plan.get("cutaways", []))
        if cutaways:
            fx = dict(fx or {}, cutaways=cutaways)
        if clip["segment"] in locked:
            original = next(locked[clip["segment"]])
            # A local edit can leave just one shot open in a locked segment.
            if original is not None:
                a, b, fx = original["src0"], original["src1"], original["fx"]
        edl.append((a, b, fx, clip["note"]))
        limits.append(dict(t0=a-.001, t1=b+.001))
        by_id[clip["segment"]] = offset
        if clip["source_db"]:
            fixes.append((a, b, clip["source_db"]))
        for window in clip.get("sourceGainWindows", []):
            left = max(a, offset + window["startMs"] / 1000)
            right = min(b, offset + window["endMs"] / 1000)
            if left < right:
                fixes.append((left, right, window["db"] - clip["source_db"]))
    tl = Timeline(edl, limits)
    # A director's explicitly revised cut retains its exact in/out times.
    skipped = [i for i,c in enumerate(plan["clips"]) if c["segment"] in locked or c["segment"] in plan["timingEdits"] or (tl.clips[i]["fx"] or {}).get("cutaways")]
    duration = grid["duration"]
    def beats_at(t):
        base = math.floor(t / duration) * duration
        return [base + b for b in grid["beats"]]
    if mix_music:
        tl.snap_cuts(beats_at, skip=skipped)
    if tl.total <= 0:
        raise ValueError("当前剪辑表没有可输出的画面")
    minimum = plan.get("minFinalSeconds", 60) or 0
    if minimum > 0 and tl.total + read(work/"outro-duration.json") < minimum:
        tl = Timeline(edl, limits)  # 保留专家原剪点，避免卡拍把合格成片剪短。
    for sid, seconds in plan.get("dialogueDurations", {}).items():
        matches = [cut for clip,cut in zip(plan["clips"], tl.clips) if clip["segment"] == sid]
        source = source_map[sid]
        if (len(matches) != 1 or (matches[0]["fx"] or {}).get("speed",1) != 1 or abs(matches[0]["src0"] - source["rough_t0"]) > .5/FPS or
                abs(matches[0]["src1"] - source["rough_t0"] - seconds) > .5/FPS):
            raise ValueError(sid + " 的实际剪点会截断剧本对白")
        if not probe(source["file"]).get("has_audio"):
            raise ValueError(sid + " 的采用原片缺少剧本对白所需的音轨")
    gaps = []
    for gap in plan.get("musicBreaks", []) if mix_music else []:
        offset = by_id[gap["segment"]]
        for clip, cut in zip(plan["clips"], tl.clips):
            if clip["segment"] != gap["segment"]:
                continue
            lo, hi = music_break_window(gap, clip, cut, offset)
            if hi > lo:
                gaps.append((lo, hi))
    music = []
    at = 0.
    for pause, resume in sorted(gaps) + [(tl.total, tl.total)] if mix_music else []:
        while at < pause - .0001:
            bg_start = at % duration
            if duration-bg_start < .0001:
                bg_start = 0.
            end = min(at + duration-bg_start, pause)
            music.append(dict(out0=at, out1=end, bgm0=bg_start, fade_out=min(.15, (end-at)/2)))
            at = end
        at = max(at, resume)
    events = []
    for event in plan.get("events", []):
        src = by_id[event["segment"]] + event["second"]
        try:
            out = tl.out(src)
        except ValueError:
            continue  # the director may have trimmed out an earlier event
        events.append(dict(name=event["name"], kind="sound", out=out))
    for a,b in gaps:
        events.extend([dict(name="配乐让位", kind="music_stop", out=a), dict(name="配乐重进",kind="music_start",out=b)])
    render_video(tl, rough, str(work), fixes)
    if (work/"临时媒体清单.json").is_file():
        from rebuild import pcm_hash, sample_count, video_seek_points
        write(work/"原声校验.json", dict(pcm=pcm_hash(work/"cut_raw.mov"), seek=video_seek_points(rough),
              samples=[sample_count(work/"clips"/f"{i:02d}.mov") for i in range(len(tl.clips))]))
    video_for_mux = _burn_optional_captions(work, request, plan, tl)
    mix(tl, str(work), bgm=request["bgm"], music=music, bgm_gain_db=plan["gain"])
    outro = outro_clip(plan.get("product")) if request.get("includeBrandOutro", True) else None
    output_dir = work/"待核验"
    output_dir.mkdir(exist_ok=True)
    outputs = mux(str(work), str(output_dir), "本集", video=video_for_mux, outro=outro)
    save_timeline(tl, str(work), rough, bgm=request["bgm"], music=music, events=events,
                  beats=grid if mix_music and grid["beats"] else None, bgm_gain_db=plan["gain"], outro=outro,
                  extra=dict(name="本集", outputs=outputs,
                             captionStyle=plan.get("captionStyle") or request.get("captionStyle") or "brand",
                             captions=plan.get("captions") or request.get("captions") or []))
    report = qa(str(work))
    actual = probe(outputs[0])
    outro_path = read(work/"timeline.json").get("outro")
    expected_outro_frames = round(probe(outro_path)["duration"] * FPS) if outro_path else 0
    if not actual.get("has_audio") or abs(report["outro_frames"] - expected_outro_frames) > 1:
        raise ValueError("成片的音轨或片尾帧数与剪辑表不同")
    if actual["duration"] < minimum:
        raise ValueError(f"含片尾的实际成片为 {actual['duration']:.3f} 秒，低于 {minimum:g} 秒。")
    duration_note = (f"正片 {tl.total:.2f} 秒，含品牌片尾 {actual['duration']:.2f} 秒。" if outro_path else
                     f"成片 {actual['duration']:.2f} 秒，无品牌片尾。")
    lines = [plan["summary"], "", duration_note, ""]
    for clip, c in zip(plan["clips"], tl.clips):
        lines.append(f"- {clip['segment']}　{c['out0']:.2f}–{c['out1']:.2f} 秒　{clip['note']}")
    (work/"剪辑说明.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    mode, directory = sys.argv[1:]
    work = Path(directory).resolve()
    request = read(work / "request.json")
    if mode == "prepare":
        prepare(work, request)
    elif mode == "finish":
        finish(work, request, read(work / "edit.json"))
    elif mode == "remix":
        from remix import remix
        remix(work, request)
    else:
        raise ValueError(mode)
