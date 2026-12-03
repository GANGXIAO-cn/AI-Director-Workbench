"""Read every decoded source frame in presentation order. Consecutive frames are tiled in display order."""
from bisect import bisect_right
import json
from math import ceil, sqrt
import re
import subprocess

from jsonschema import validate

from .errors import Rejected
from .storage import canonical, write_atomic


MAX_FRAMES_PER_SHEET = 150
SHEETS_PER_BATCH = 3


def frame_sheets(source, start, duration, folder):
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / "layout.json"
    if manifest.is_file():
        layout = json.loads(manifest.read_bytes())
        if all((folder / f"sheet-{i + 1:06}.jpg").is_file() for i in range(layout["sheetCount"])):
            return layout
    decode = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-y", "-ss", str(start),
              "-i", str(source), "-map", "0:v:0", "-an"]
    trim = f"trim=end={duration}"
    probe = subprocess.run([*decode, "-vf", trim + ",showinfo=checksum=0", "-fps_mode", "passthrough",
                            "-f", "null", "-"], capture_output=True, text=True)
    stamps = re.findall(r"Parsed_showinfo[^\n]*?\bn:\s*(\d+)\s+pts:\s*-?\d+\s+pts_time:([\d.eE+-]+)", probe.stderr)
    times = [float(t) for _, t in stamps]
    if probe.returncode or not times or times != sorted(times) or any(int(n) != i for i, (n, _) in enumerate(stamps)):
        raise Rejected("未能完整解码分段的所有帧")
    per_sheet = min(MAX_FRAMES_PER_SHEET, ceil(len(times) / SHEETS_PER_BATCH))
    size = re.search(r"Parsed_showinfo[^\n]*?\bs:(\d+)x(\d+)", probe.stderr)
    if not size:
        raise Rejected("未能读取原片画幅")
    w, h = map(int, size.groups())
    cols = max(1, min(per_sheet, round(sqrt(per_sheet * h / w))))
    rows = ceil(per_sheet / cols)
    filters = (f"{trim},scale=w='min(iw,{min(768, 2400//cols)})':h='min(ih,{min(768, 2400//rows)})':"
               "force_original_aspect_ratio=decrease:force_divisible_by=2,"
               "pad=iw+4:ih+22:2:20:color=0x333333,"
               "drawtext=text='#%{n}  %{pts} s':fontsize=14:fontcolor=white:x=4:y=2:start_number=1,"
               f"tile={cols}x{rows}:nb_frames={per_sheet}")
    render = subprocess.run([*decode, "-v", "error", "-vf", filters, "-fps_mode", "passthrough",
                             "-q:v", "3", str(folder / "sheet-%06d.jpg")], capture_output=True)
    count = ceil(len(times)/per_sheet)
    if render.returncode or not all((folder / f"sheet-{i+1:06}.jpg").is_file() for i in range(count)):
        raise Rejected("全帧组合图生成不完整")
    layout = dict(times=times, columns=cols, rows=rows, perSheet=per_sheet, sheetCount=count)
    write_atomic(manifest, canonical(layout))
    return layout


def analyze_frames(source, start, duration, directory, intervals, schema, context, dispatch):
    folder = directory / "all-frames"
    layout = frame_sheets(source, start, duration, folder)
    times, per_sheet = layout["times"], layout["perSheet"]
    starts = [iv["t0"] for iv in intervals]
    actions = [[] for _ in intervals]
    entities = {k: {} for k in ("characters", "scenes", "props")}
    briefs, theme = [], ""
    # Bound image payload and preserve absolute positions even for VFR inputs.
    batch_size = SHEETS_PER_BATCH * per_sheet
    usage = []
    for first in range(0, len(times), batch_size):
        end = min(first + batch_size, len(times))
        covered = sorted({max(0, bisect_right(starts, t)-1) for t in times[first:end]})
        tags = [intervals[i]["tag"] for i in covered]
        cache = folder / f"analysis-{first+1}-{end}.json"
        if cache.is_file():
            result = json.loads(cache.read_bytes())
        else:
            sheets = [folder / f"sheet-{i//per_sheet+1:06}.jpg" for i in range(first, end, per_sheet)]
            prompt = (f"逐帧观察本批第 {first+1} 至 {end} 帧，全段共 {len(times)} 帧。"
                      f"图片按时间排列，每行 {layout['columns']} 格，逐行从左往右、从上往下。每张至多前 {per_sheet} 格为画面，只看有时间戳的格。"
                      f"各帧在本段的秒数依次为 {times[first:end]}。仅按这些区间依次返回 beats：{tags}。"
                      "action 用简体中文记录可见动作与跳变。短暂动作注明格内位置、起止时间；不要把跨格重复的同一物体数成多个。"
                      "每个带编号的格是不同时间的一帧，格线和时间标签不是场景内容。物体位置按格内坐标判断。"
                      "直接查看消息中附上的组合图并返回 JSON；不要调用工具、执行脚本或另行读取文件。"
                      "只提供了图像，sound 和 dialogue 留空。列出真实角色、场景和交互道具，"
                      "给导演看的原片名称 origName、外观描述 visualDesc、差异设计 diffDesign、段摘要 brief 和故事主题 storyTheme 全部使用简体中文。原片名称用简短名词；同一对象跨段同名。suggestedReplaceName 是简短中文名称（保留 MILO、LEO 等专名），没有建议就留空。只有用于生图的 imagePromptEn 写英文，具体描述目标外观。"+context)
            work = folder / f"batch-{first+1}-{end}" / "work"
            outcome = dispatch(prompt, sheets, work)
            if not outcome.ok:
                raise Rejected(f"第 {first+1}–{end} 帧：{outcome.diagnostic or '模型未返回结果'}")
            result = outcome.structured
            validate(result, schema)
            if len(result["beats"]) != len(covered) or any(not b["action"].strip() for b in result["beats"]):
                raise Rejected(f"第 {first+1}–{end} 帧的回包未覆盖本批区间")
            result["readingUsage"] = outcome.usage
            write_atomic(cache, canonical(result))
        usage.append(result.get("readingUsage"))
        for idx, beat in zip(covered, result["beats"]):
            actions[idx].append(beat["action"].strip().removeprefix(intervals[idx]["tag"]).strip())
        for kind, records in entities.items():
            for item in result[kind]:
                records.setdefault(item["origName"].strip().casefold(), item)
        briefs.append(result["brief"])
        theme = theme or result["storyTheme"]
    beats = [dict(action=" ".join(lines) or "此区间没有解码帧。",
                  sound="", dialogue="") for lines in actions]
    return dict(source="all-frames", frameCount=len(times), sheetCount=layout["sheetCount"],
                batchCount=len(usage), batchUsage=usage, storyTheme=theme,
                brief=" ".join(dict.fromkeys(briefs)), beats=beats,
                **{kind:list(records.values()) for kind,records in entities.items()})
