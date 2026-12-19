"""Apply director notes to adopted material and mix one local final movie."""
import json
import logging
import math
import os
import re
import subprocess
import time
from contextlib import nullcontext
from pathlib import Path

from . import production_steps, cuthistory
from .cloudtask import PollInterrupted
from .db import connect
from .storage import canonical, file_sha256, sha256_bytes, write_atomic

ACTIONS = ("trim_head", "trim_tail", "set_start", "set_end", "speed", "bgm_db", "source_db", "restore_dialogue", "replan")
OP = {"type":"object","properties":{
    "action":{"type":"string","enum":list(ACTIONS)}, "segment":{"type":"string"},
    "value":{"type":"number"}}, "required":["action","segment","value"],"additionalProperties":False}
SCHEMA = {"type":"object","properties":{"reply":{"type":"string"},
          "edits":{"type":"array","items":OP}}, "required":["reply","edits"],"additionalProperties":False}
GUIDANCE = ("精剪咨询、询问进度、讨论可能性时 edits 返回空数组。导演要求改片时把本条消息转为 edits，"
            "不要重放历史意见。trim_head/trim_tail 是从当前段首/尾再缩短的秒数；set_start/set_end 是原片的绝对秒数；"
            "speed 是播放倍速(0.5到2)，source_db 是该段原声增益，bgm_db 是整集配乐增益，单位为分贝。"
            "bgm_db 的 segment 为空。局部 replan 必须按本集真实段号逐项列出。结合已采用剪点和此前意见理解节奏要求。"
            "导演指出成片缺陷就是修改意见。对白被截断时用 restore_dialogue，段号取自本集，value=0；保护整段连续原声，无需猜台词秒数。支持专家重排时，导演要求保留对白并切换已有镜头，或反馈涉及剧情、画面穿帮、物件状态、局部构图和镜头连续性，都用 replan，由成片画面复核导演原话；其他段内剪点问题也用 replan，segment 填问题所在段、value=0，系统会将原反馈和采用剧本交给精剪师。仅执行当前能力支持的改动，超出能力要明确说明。回复描述拟调整内容，执行状态由工作台显示。")


# Timecodes in review notes refer to the rendered movie, including beat-adjusted cuts.
_TIME = r"(?:\d{1,3}:){0,2}\d+(?:\.\d+)?"
_SEC_UNIT = r"(?:秒|s(?![A-Za-z0-9_]))"
_TIME_RANGE = re.compile(rf"(?<![\d.:])({_TIME})\s*({_SEC_UNIT})?\s*(?:至|到|[-~～–—])\s*({_TIME})\s*({_SEC_UNIT})?", re.I)
_TIME_POINT = re.compile(rf"(?<![\d.:])({_TIME})\s*({_SEC_UNIT})|(?<![\d.:])(\d+(?::\d{{2}}){{1,2}}(?:\.\d+)?)", re.I)


def feedback_windows(text):
    def seconds(value):
        total = 0
        for part in value.split(':'):
            total = total * 60 + float(part)
        return total
    windows = []
    for match in _TIME_RANGE.finditer(text):
        first, first_unit, last, unit = match.groups()
        after = text[match.end():]
        is_decimal_range = (
            '.' in first and '.' in last
            and not re.match(r'\s*(?:[A-Za-z0-9_]|倍|分贝|dB)', after, re.I)
            and not re.search(r'-$', text[:match.start()])
        )
        if first_unit or unit or ':' in first or ':' in last or is_decimal_range:
            start, end = seconds(first), seconds(last)
            if end < start:
                raise ValueError('精剪返修的结束时间早于开始时间')
            windows.append((start, end))
    remainder = _TIME_RANGE.sub(' ', text)
    for match in _TIME_POINT.finditer(remainder):
        point = seconds(match[1] or match[3])
        windows.append((point, point))
    return windows


def revision_hits(item, spans):
    """A point on an edit belongs to both shots. A range has an exclusive end."""
    start, end = item.get('start'), item.get('end')
    if start is None and end is None:
        return []
    if start is None:
        start = end
    if end is None:
        end = start
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or end < start:
        raise ValueError('精剪返修的结束时间早于开始时间')
    if start == end:
        hits = [i for i, (_, left, right) in enumerate(spans) if left <= start <= right]
    else:
        hits = [i for i, (_, left, right) in enumerate(spans) if left < end and start < right]
    if not hits:
        raise ValueError(f'返修时间 {start:g}–{end:g} 秒未落在本版成片的剪辑表内')
    return hits


def resolve_structured_revisions(revisions, segments, spans):
    """Map structured expert finecut revisions (time windows and/or explicit segments) onto reviewed spans."""
    ids = list(segments)
    valid_ids = set(ids)
    explicit = set()
    for item in revisions:
        if not isinstance(item, dict):
            raise ValueError('精剪返修项格式无效')
        seg = item.get('segment')
        if seg is not None:
            if not isinstance(seg, str) or seg not in valid_ids:
                raise ValueError(f'精剪返修段号 {seg!r} 不属于当前候选分段')
            explicit.add(seg)
        explicit.update(spans[i][0] for i in revision_hits(item, spans))
    if not explicit:
        raise ValueError('精剪返修意见缺少有效时间点或段号')
    return [sid for sid in ids if sid in explicit]


def named_segments(text, ids):
    from .generationids import clauses
    explicit, excluded = set(), set()
    for part, readonly in clauses(text):
        target = excluded if readonly else explicit
        target.update(sid for sid in ids if re.search(
            r'(?<![A-Za-z0-9_-])'+re.escape(sid)+r'(?![A-Za-z0-9_-])', part))
        for word in re.findall(r'第\s*([0-9]+|[一二三四五六七八九十])\s*段', part):
            n=int(word) if word.isdecimal() else '一二三四五六七八九十'.index(word)+1
            if 1<=n<=len(ids):
                target.add(ids[n-1])
    return explicit, excluded


def replan_targets(data,delivery,folder,text,segments,*,spans=None):
    from .generationids import clauses
    ids=list(segments)
    explicit, excluded = named_segments(text, ids)
    windows = [w for part, skip in clauses(text) if not skip for w in feedback_windows(part)]
    if windows and spans is not None:
        explicit = set()
        for start, end in windows:
            if start == end:
                hits = [sid for sid, left, right in spans if left <= start <= right]
            else:
                hits = [sid for sid, left, right in spans if left < end and start < right]
            if not hits:
                raise ValueError(f'返修时间 {start:g}–{end:g} 秒未落在本版成片的剪辑表内')
            explicit.update(hits)
    if explicit & excluded:
        raise ValueError("剪辑目标与指定保留的片段冲突")
    if explicit:return [sid for sid in ids if sid in explicit]
    if excluded:
        raise ValueError("只提到了参考或保留片段，缺少本次修改位置")
    from .videoreview import media_verdict
    schema=dict(type='object',properties=dict(segments=dict(type='array',items=dict(type='string',enum=ids))),
                required=['segments'],additionalProperties=False)
    result=media_verdict(data,delivery,'expert','finecut_scope',folder,'只定位本次意见对应的已有片段，不编剪辑表。'
                         +json.dumps(dict(feedback=text,segments=segments),ensure_ascii=False),schema)['result']['segments']
    if not result or set(result)-set(ids):raise ValueError('精剪反馈缺少可定位的段号')
    return list(dict.fromkeys(result))


def bind_director_targets(edits, named, rows):
    """Resolve explicit names once, before any editing action is queued."""
    lookup = {s["displayId"]:s["id"] for s in rows if s.get("displayId")}
    sources = {item["source"]: item["segment"] for item in named if "source" in item}
    allowed = {n["segment"] for n in named}
    result = []
    for op in edits:
        sid = op["segment"]
        if op["action"] == "bgm_db":
            raise ValueError("点名局部段时不能同时调整整集配乐")
        if op["action"] == "replan" and not sid:
            result.extend(dict(op,segment=s) for s in dict.fromkeys(r["segment"] for r in named))
            continue
        choices = {sid,lookup.get(sid),sources.get(sid)} & allowed
        if not sid and len(allowed) == 1:
            choices = set(allowed)
        if len(choices)!=1:
            raise ValueError("本次剪辑操作与点名的生成段不一致")
        target = choices.pop()
        if (any("source" in r and r["segment"] == target for r in named)
                and op["action"] not in ("replan", "source_db")):
            result.append(dict(action="replan",value=0,segment=target))
        else:
            result.append(dict(op,segment=target))
    return result


def director_edits(text, raw, basis, revise):
    from .generationids import revision_targets
    ids = [item["段"] for item in basis["分段"]]
    rows = basis.get("生成段对照", [])
    if not raw and not revise:
        return []
    named, excluded = revision_targets(text, rows)
    if not rows:
        targets, skip = named_segments(text, ids)
        excluded = [dict(segment=s) for s in ids if s in skip]
        # Preserve combined requests for e.g. one cut and a global music adjustment.
        if excluded:
            named = [dict(segment=s) for s in ids if s in targets]
    if excluded and not named:
        raise ValueError("只提到了参考或排除范围，不能据此重剪")
    if any(a["segment"] == b["segment"] and (
            not a.get("source") or not b.get("source") or a["source"] == b["source"])
            for a in named for b in excluded):
        raise ValueError("点名范围与要求保留的位置冲突")
    if named:
        if not raw and revise:
            raw = [dict(action="replan", segment="", value=0)]
        raw = bind_director_targets(raw, named, rows)
    edits = operations(raw, ids)
    for op in edits:
        matches = [r for r in named if r["segment"] == op["segment"] and "source" in r]
        if matches:
            op["sourceWindows"] = matches
    return edits


def operations(raw, segments, *, stored=False):
    from jsonschema import validate
    # Only the workbench can attach a source window, after checking the model's response.
    if stored:
        from .cutwindows import validate_windows
        for op in raw:
            if isinstance(op, dict) and "sourceWindows" in op:
                validate_windows(op)
        payload = [{k:v for k,v in op.items() if k != "sourceWindows"} if isinstance(op,dict) else op for op in raw]
    else:
        payload = raw
    validate(payload, SCHEMA["properties"]["edits"])
    for op in raw:
        action, value = op["action"], op["value"]
        if (op["segment"] != "" if action == "bgm_db" else op["segment"] not in segments and not (action=="replan" and not op["segment"])):
            raise ValueError("修改意见没有对应本集素材")
        lo, hi = (0.5, 2) if action == "speed" else (-96, 12) if action.endswith("_db") else (0, math.inf)
        if action in ("replan","restore_dialogue") and value != 0:
            raise ValueError("重剪指令无需指定秒数")
        if not math.isfinite(value) or not lo <= value <= hi:
            raise ValueError("剪辑参数超出可用范围")
    return raw


def notes(db, delivery):
    return [dict(text=r[0], edits=json.loads(r[1])) for r in db.execute(
        "SELECT f.text,e.edits FROM finecut_edit e JOIN free_turn f ON f.id=e.turn "
        "WHERE e.delivery=? ORDER BY e.rowid", (delivery,))]


def undo_last_edit(wb, queue, delivery):
    from .db import transaction
    with transaction(wb.db_path) as db:
        last = db.execute("SELECT rowid FROM finecut_edit WHERE delivery=? ORDER BY rowid DESC LIMIT 1", (delivery,)).fetchone()
        if not last:
            raise ValueError("当前没有可撤销的精剪修改记录")
        db.execute("DELETE FROM finecut_edit WHERE rowid=?", (last[0],))
    info = queue.view(delivery)["music"]
    if info and info.get("handoff"):
        folder = (queue.data / info["handoff"]).parent
        receipt = status(folder)
        if receipt.get("state") == "修改受阻":
            write_atomic(folder / "render.json", canonical({k: v for k, v in receipt.items() if k not in ("state", "error", "blocked", "action")}))
    queue.wake.set()
    return queue.view(delivery)


def script_material(root):
    def read(name):
        path = root / "交接来源" / name
        return json.loads(path.read_bytes()) if path.is_file() else {}
    script, board = read("剧本.json"), read("制作方案.json")
    def spoken(value):
        return bool(value and str(value).strip().strip("。.!！").casefold() not in
                    ("", "无", "无对白", "无台词", "无对话", "无台詞", "none", "n/a", "no dialogue"))
    segments = script.get("shootingSegments", [])
    dialogue = {s["id"] for s in segments if spoken(s.get("dialogue"))}
    scenes = {s["id"] for s in script.get("scenes", []) if spoken(s.get("dialogue"))}
    for shot in board.get("shots", []):
        origin = shot.get("origin") or {}
        scene = origin.get("scene") if isinstance(origin, dict) else origin
        if shot.get("dialogueCues") or (not segments and scene in scenes):
            dialogue.add(shot["segment"])
    return script, dialogue


def check_dialogue_changes(changes, protected):
    if not changes:
        return
    for op in changes[-1]["edits"]:
        if op["segment"] in protected and op["action"] in {"set_start", "set_end", "trim_head", "trim_tail", "speed"}:
            raise ValueError(op["segment"] + " 含剧本对白，当前没有实测的对白起止时间，无法安全执行指定剪点或变速")


def timeline(inputs, changes):
    from .cutwindows import set_gain
    clips = {c["segment"]:dict(segment=c["segment"], video=c["video"], start=c["review"]["usableStart"],
              end=c["review"]["usableEnd"], speed=1, source_db=0) for c in inputs["clips"]}
    gain = -16
    for change in changes:
        for op in operations(change["edits"], clips, stored=True):
            kind, value = op["action"], op["value"]
            if kind == "bgm_db":
                gain = value
                continue
            if kind == "replan":
                continue
            c = clips[op["segment"]]
            if kind == "trim_head": c["start"] += value
            elif kind == "trim_tail": c["end"] -= value
            elif kind == "set_start": c["start"] = value
            elif kind == "set_end": c["end"] = value
            elif kind == "source_db": set_gain(c, op)
            elif kind == "restore_dialogue":
                c.update(restore_dialogue=True, source_db=0)
                c.pop("sourceGainWindows", None)
            else: c[kind] = value
    return list(clips.values()), gain


def probe(path):
    return json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(path)],timeout=30))


def movie_spans(data, inputs, changes, dialogue):
    clips, _ = timeline(inputs, changes)
    elapsed = 0
    spans = []
    for clip in clips:
        if clip['segment'] in dialogue or clip.get('restore_dialogue'):
            video = next(s for s in probe(data/clip['video'])['streams'] if s['codec_type'] == 'video')
            duration = float(video['duration'])
        else:
            duration = (clip['end'] - clip['start']) / clip['speed']
        spans.append((clip['segment'], elapsed, elapsed + duration))
        elapsed += duration
    return spans


def render(data, inputs, changes, output, dialogue=(), *, copy_picture=None):
    clips, gain = timeline(inputs, changes)
    check_dialogue_changes(changes, set(dialogue) | {c["segment"] for c in clips if c.get("restore_dialogue")})
    args, filters, labels = [], [], []
    duration = 0
    for i,c in enumerate(clips):
        path = data/c["video"]
        info = probe(path)
        vid = next(s for s in info["streams"] if s["codec_type"]=="video")
        if i == 0:
            width, height = (int(vid[k])//2*2 for k in ("width","height"))
        if c["segment"] in dialogue or c.get("restore_dialogue"):
            if not any(s["codec_type"] == "audio" for s in info["streams"]):
                raise ValueError(c["segment"] + " 的采用原片缺少剧本对白所需的音轨")
            c.update(start=0, end=float(vid.get("duration") or info["format"]["duration"]), speed=1)
        start, end, speed = c["start"], c["end"], c["speed"]
        length = (end-start)/speed
        if length < .08 or end > float(vid.get("duration") or info["format"]["duration"])+.05:
            raise ValueError(c["segment"]+" 的剪点超出片长或可用区间太短")
        args.extend(["-ss",str(start),"-t",str(end-start),"-i",str(path)])
        if copy_picture is None:
            filters.append(f"[{i}:v]setpts=(PTS-STARTPTS)/{speed},fps=30,scale={width}:{height}:force_original_aspect_ratio=decrease,"
                           f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[v{i}]")
        local_gain = "".join(
            f",volume={w['db']-c['source_db']}dB:enable='gte(t,{w['startMs']/1000-start})*lt(t,{w['endMs']/1000-start})'"
            for w in c.get("sourceGainWindows", []))
        source = f"[{i}:a]aresample=48000,asetpts=PTS-STARTPTS{local_gain},atempo={speed},volume={c['source_db']}dB,apad" if any(
            s["codec_type"]=="audio" for s in info["streams"]) else "anullsrc=r=48000:cl=stereo"
        filters.append(f"{source},aformat=channel_layouts=stereo,atrim=duration={length}[a{i}]")
        labels.append(f"[v{i}][a{i}]" if copy_picture is None else f"[a{i}]")
        duration += length
    n=len(clips)
    mix_music = inputs.get("musicState") != "backup"
    if mix_music:
        args.extend(["-stream_loop","-1","-i",str(data/inputs["bgm"])])
    if copy_picture is None:
        concat=f"concat=n={n}:v=1:a=1[v][original]"
        video_args=["-map","[v]","-c:v","libx264","-preset","veryfast","-crf","18"]
    else:
        args.extend(["-i",str(copy_picture)])
        concat=f"concat=n={n}:v=0:a=1[original]"
        video_args=["-map",f"{n+int(mix_music)}:v:0","-c:v","copy"]
    filters.append("".join(labels)+concat)
    if mix_music:
        filters.extend([f"[{n}:a]volume={gain}dB,atrim=duration={duration}[music]",
                        "[original][music]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.97:latency=1[a]"])
    else:
        filters.append("[original]alimiter=limit=0.97:latency=1[a]")
    production_steps.step("工作台正在编码成片")
    result = subprocess.run(["ffmpeg","-nostdin","-loglevel","error","-y",*args,"-filter_complex",";".join(filters),
                 *video_args,"-map","[a]","-c:a","aac",
                 "-b:a","192k","-movflags","+faststart",str(output)],capture_output=True,timeout=1800)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace")[-450:])
    actual=probe(output)
    if {s["codec_type"] for s in actual["streams"]} != {"audio","video"} or abs(float(actual["format"]["duration"])-duration)>max(.25,n/30):
        raise ValueError("成片音视频轨或时长核验失败")


def status(folder):
    path=folder/"render.json"
    if not path.is_file():
        return {}
    with path.open("rb") as f:
        saved=json.load(f)
        recorded_at=os.fstat(f.fileno()).st_mtime
    if saved.get("startedAt") is None:
        if saved.get("state")=="渲染中":
            saved["startedAt"]=recorded_at
        elif saved.get("state")=="已出片":
            request=folder/"精剪过程/request.json"
            if request.is_file() and request.stat().st_mtime<=recorded_at:
                saved.update(startedAt=request.stat().st_mtime, endedAt=recorded_at)
    return saved


def revision_for(source, changes):
    return sha256_bytes(canonical([file_sha256(source), changes]))


def progress(data, db, delivery):
    from contextlib import closing
    import sqlite3
    queue = data/"video-production/queue.sqlite"
    if not queue.is_file():
        return False, False
    with closing(sqlite3.connect(queue.as_uri()+"?mode=ro", uri=True)) as source_db:
        if not source_db.execute("SELECT 1 FROM sqlite_master WHERE name='soundtrack'").fetchone():
            return False, False
        row = source_db.execute("SELECT handoff FROM soundtrack WHERE delivery=?", (delivery,)).fetchone()
    if not row or not row[0] or not (data/row[0]).is_file():
        return False, False
    source = data/row[0]
    receipt = status(source.parent)
    done = receipt.get("state") == "已出片" and (source.parent/"final.mp4").is_file() and (
        receipt.get("published") == revision_for(source, notes(db, delivery)))
    completed_at = (receipt.get("endedAt") or (source.parent/"render.json").stat().st_mtime) if done else None
    return True, completed_at


def authorize_recovery(folder):
    """Resume a corrected local edit failure or explicitly replace ended unknown text calls."""
    from . import mediarequests
    if not folder.is_dir():
        return False
    receipt = status(folder)
    pending = mediarequests.pending_media(folder)
    records = mediarequests.authorize_media_retries(folder) if pending else []
    if receipt.get("state") == "已出片":
        work = folder/"精剪过程"
        handoff, request = work/"局部返修交接.json", work/"request.json"
        if handoff.is_file() and request.is_file():
            scope = json.loads(handoff.read_bytes())
            if (scope.get("revision") == receipt.get("published") and (folder/"inputs.json").is_file()
                    and scope.get("inputSha256") == sha256_bytes(canonical(json.loads((folder/"inputs.json").read_bytes())))
                    and not json.loads(request.read_bytes()).get("preserveSourceFrame")):
                write_atomic(folder/"render.json", canonical(dict(receipt, state="等待恢复精剪", error="", retryAt=0)))
                return True
    if not records and receipt.get("state") != "修改受阻":
        return False
    if receipt and receipt.get("state") in ("精剪待恢复", "修改受阻", "等待自动重试"):
        write_atomic(
            folder / "render.json",
            canonical(
                dict(
                    receipt,
                    state="等待恢复精剪",
                    error="",
                    retryAt=0,
                    endedAt=time.time(),
                )
            ),
        )
    return True


def _scan_notes(db, deliveries):
    """Materialize one poll's notes in edit order, leaving no open read cursor."""
    grouped = {}
    for delivery, text, edits in db.execute(
        "SELECT e.delivery,f.text,e.edits FROM finecut_edit e JOIN free_turn f ON f.id=e.turn "
        "WHERE e.delivery IN (SELECT value FROM json_each(?)) ORDER BY e.rowid",
        (json.dumps(deliveries),),
    ):
        grouped.setdefault(delivery, []).append(dict(text=text, edits=json.loads(edits)))
    return grouped


def advance(wb, queue, *, scan_db=None):
    with queue.db() as db:
        ready = db.execute("SELECT delivery,handoff FROM soundtrack s WHERE handoff IS NOT NULL AND NOT EXISTS (SELECT 1 FROM episode_control c WHERE c.delivery=s.delivery AND (c.paused=1 OR c.ended=1))").fetchall()
        ended = db.execute("SELECT handoff FROM soundtrack JOIN episode_control USING(delivery) WHERE ended=1 AND handoff IS NOT NULL").fetchall()
    from . import finecutmedia as media
    for row in ended:
        folder = (queue.data/row[0]).parent
        ledger = folder/media.WORK/media.LEDGER
        if ledger.is_file() and (media.read(ledger)["files"] or (folder/"上一版成片.mp4").is_file()
                                 or (folder/media.PENDING).is_file() and media.read(folder/media.PENDING)):
            with media.exclusive(folder) as acquired:
                if acquired:
                    media.finish_publication(folder)
                    media.finish_cleanup(folder)
                    media.close_comparison(folder)
    if not ready:
        return
    from .expertrules import held_deliveries, media_hold
    held = held_deliveries(queue.data)
    ready = [(d, h) for d, h in ready if d not in held]
    if not ready:
        return
    with (nullcontext(scan_db) if scan_db is not None else connect(wb.db_path)) as db:
        # Never dispatch editing for text-only episodes, even during recovery.
        skip = {r[0] for r in db.execute(
            "SELECT d.id FROM delivery d JOIN kickoff k ON k.episode_id=d.episode_id "
            "WHERE d.id IN (SELECT value FROM json_each(?)) AND json_extract(k.spec,'$.skipVideoGeneration')=1",
            (json.dumps([d for d, _ in ready]),))} if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kickoff'").fetchone() else set()
        ready = [(d, h) for d, h in ready if d not in skip]
        if not ready:
            return
        changes = _scan_notes(db, [d for d, _ in ready])
    for delivery, handoff in ready:
        source = queue.data/handoff
        folder = source.parent
        if not folder.is_dir():
            continue
        saved = status(folder)
        ledger = folder/media.WORK/media.LEDGER
        pending = folder/media.PENDING
        if (saved.get("state") == "已出片" and (folder/"final.mp4").is_file()
                and not (pending.is_file() and pending.stat().st_size > 2)
                and not (ledger.is_file() and media.read(ledger)["files"])):
            if saved.get("published") == revision_for(source, changes.get(delivery, [])):
                continue
        with media.exclusive(folder) as acquired:
            # A preceding render may have taken minutes. Recheck live holds before
            # doing work. _advance_delivery reads the latest edits under the lock.
            if acquired and not queue.is_ended(delivery) and not media_hold(queue.data, delivery):
                try:
                    _advance_delivery(wb, queue, delivery, source)
                except (OSError, ValueError, KeyError) as exc:
                    logging.getLogger(__name__).warning("精剪恢复未完成 %s: %s", delivery, exc)


def _advance_delivery(wb, queue, delivery, source):
    from .videoreview import verify_movie, media_verdict, MediaCallError, MediaSubmissionUnknown
    from .bundledfinecut import FeedbackMismatch, FinecutRevisionPending, MusicMixError, is_music_mix_failure
    from . import finecutmedia as media
    folder = source.parent
    media.finish_publication(folder)
    with connect(wb.db_path) as db:
        changes=notes(db, delivery)
        project=db.execute("SELECT p.config_id,d.* FROM delivery d JOIN episode e ON e.id=d.episode_id "
                           "JOIN project p ON p.id=e.project_id WHERE d.id=?", (delivery,)).fetchone()
    revision=revision_for(source,changes)
    previous=status(folder)
    if previous.get("state") == "音轨重混中":
        # The exclusive lock distinguishes a live remix from one interrupted before publication.
        from .audioremix import resume_interrupted
        resume_interrupted(queue, delivery, folder)
        return
    blocked_stuck = (
        previous.get("state") == "精剪待恢复"
        or (previous.get("state") == "修改受阻" and (bool(changes) or previous.get("recoveryVersion") == 2)
            and not is_music_mix_failure(previous.get("error") or ""))
    )
    if previous.get("revision")==revision and (blocked_stuck or previous.get("retryAt",0)>time.time() or
            previous["state"]=="已出片" and (folder/"final.mp4").is_file()):
        if previous.get("state") == "已出片":
            media.finish_cleanup(folder)
        return
    started = previous.get("startedAt") if previous.get("revision")==revision and previous.get("state")=="渲染中" else None
    started = started or time.time()
    def record(state, **extra):
        write_atomic(folder/"render.json", canonical(dict(revision=revision,state=state,startedAt=started,
            endedAt=None if state=="渲染中" else time.time(),hasUserChanges=bool(changes),recoveryVersion=2,**extra)))
    last=previous.get("published")
    cuthistory.preserve_existing(folder)
    record("渲染中", published=last, action="工作台正在准备精剪素材")
    try:
        def report(label):
            queue.check_dispatch(delivery)
            production_steps.save_step(folder, label)
            record("渲染中", published=last, action=label)
        with production_steps.observe(report):
            inputs=json.loads(source.read_bytes())
            if (project and "manifest_hash" in project.keys() and project["manifest_hash"]
                    and inputs.get("bgm") and "musicState" not in inputs):
                # An old handoff belongs to one checked package, not today's adopted copy.
                from .videoplan import delivery_reader
                from .productionmusic import music_state
                _, read = delivery_reader(queue.data/project["relpath"], delivery, project["manifest_hash"])
                if music_state(read("episode.json")) == "backup":
                    inputs = dict(inputs, musicState="backup")
            finding = None
            if project and project["config_id"] in ("puggy", "marketing_tiktok"):
                from . import bundledfinecut
                work = folder/media.WORK
                media.start(work)
                with media.track(work):
                    finding = bundledfinecut.render(queue.data,delivery,inputs,changes,folder/"rendering.mp4")
            else:
                from .effectiveversions import LIMIT, capped_cut, cut_edition
                from .videoreview import accept_last_cut
                script, dialogue = script_material(queue.data/project["relpath"]) if project else ({}, set())
                context=dict(script=script, clips=inputs["clips"], directorChanges=changes, dialogue=sorted(dialogue))
                if inputs.get("musicState") == "backup":
                    context["独立配乐"] = "仅备用，保留原声，不自动混入配乐。"
                elif inputs.get("bgmListened") and inputs.get("bgmListening"):
                    context["配乐试听意见（原曲秒数，仅作剪辑参考）"] = inputs["bgmListening"]
                ids=[c["segment"] for c in inputs["clips"]]
                feedback_path = folder / '专家续修.json'
                pending = json.loads(feedback_path.read_bytes()) if feedback_path.is_file() else {}
                if pending.get('revision') == revision:
                    context.update(pending['feedback'])
                def plan_stamp(plan):
                    return sha256_bytes(canonical([revision, plan["edits"], sorted(dialogue)]))
                capped = capped_cut(folder, revision)
                locked = None
                if capped:
                    latest = folder/"剪辑表"/"finecut_plan.json"
                    old_plan = json.loads(latest.read_bytes()).get("result") if latest.is_file() else None
                    locked = cuthistory.plan_at_limit(folder, capped, plan_stamp, context.get("上版剪辑表"), old_plan)
                prior_file=folder/"已采用剪辑表.json"
                prior=json.loads(prior_file.read_bytes()) if prior_file.is_file() else {}
                inherited=prior.get('plan') if last and prior.get('published')==last else None
                if last and not inherited:
                    old=folder/"剪辑表"/"finecut_plan.json"
                    encoded=folder/"encoded.json"
                    if old.is_file() and encoded.is_file():
                        plan=json.loads(old.read_bytes())['result']
                        stamp=sha256_bytes(canonical([last,plan['edits'],sorted(dialogue)]))
                        if json.loads(encoded.read_bytes()).get('plan')==stamp:inherited=plan
                pending_changes=changes
                for n in range(len(changes),-1,-1):
                    if revision_for(source,changes[:n])==last:
                        pending_changes=changes[n:]
                        break
                audio_only=bool(last and pending_changes and all(op['action'] in ('source_db','bgm_db') for change in pending_changes for op in change['edits']))
                if audio_only and not inherited:
                    raise ValueError('缺少已交片的剪点记录，无法按原剪点重建原声')
                repair_ids={op['segment'] for change in pending_changes for op in change['edits'] if op['action']=='replan' and op['segment']}
                if inherited and not locked:
                    for change in pending_changes:
                        if any(op['action']=='replan' and not op['segment'] for op in change['edits']):
                            repair_ids.update(replan_targets(queue.data,delivery,folder,change['text'],ids))
                for attempt in range(2):
                    retry=context.get('上版具体修改意见')
                    if retry and not locked:
                        inherited=context['上版剪辑表']
                        retry = retry.partition('；独审：')[0]
                        context['上版具体修改意见'] = retry
                        previous_changes = [dict(edits=inherited['edits']), *changes]
                        spans = movie_spans(queue.data, inputs, previous_changes, dialogue)
                        if context.get('revisions'):
                            repair_ids = set(resolve_structured_revisions(context['revisions'], ids, spans))
                        else:
                            repair_ids = set(replan_targets(queue.data,delivery,folder,retry,ids,spans=spans))
                    if inherited and repair_ids and not locked:
                        context.update(clips=[c for c in inputs['clips'] if c['segment'] in repair_ids],
                                       script={'shootingSegments':[r for r in script.get('shootingSegments',[]) if r['id'] in repair_ids]},
                                       directorChanges=pending_changes,allowedSegments=sorted(repair_ids),
                                       previousEdits=[op for op in inherited['edits'] if op['segment'] in repair_ids])
                        context.pop('上版剪辑表',None)
                    answer=locked or (inherited if inherited and not repair_ids else None) or media_verdict(queue.data,delivery,"create","finecut_plan",folder/"剪辑表",
                        "为本集拟剪辑表。以逐段采用区间为基础，只给必要的段内剪点和速度，沿用原剪点时 edits 为空。"
                        "导演已有操作在你的剪辑表之后另行执行，不要重复。对白段完整保留。"+json.dumps(context,ensure_ascii=False),SCHEMA)["result"]
                    try:
                        edits=operations(answer["edits"],ids)
                        if inherited and repair_ids and not locked:
                            edits=[op for op in inherited['edits'] if op['segment'] not in repair_ids]+[op for op in edits if op['segment'] in repair_ids]
                            answer=dict(answer,edits=edits)
                        check_dialogue_changes([dict(edits=edits)],dialogue)
                        candidate = folder/"rendering.mp4"
                        stamp = plan_stamp(answer)
                        from .expertrules import media_item
                        actual_changes = [dict(edits=edits), *changes]
                        clips, gain = timeline(inputs, actual_changes)
                        windows = [w for change in pending_changes for op in change["edits"]
                                   if op["action"] == "replan" for w in op.get("sourceWindows", [])]
                        if inherited and windows:
                            from .cutwindows import check_plan
                            old, old_gain = timeline(inputs, [dict(edits=inherited["edits"]), *changes])
                            check_plan(dict(cuts=old), dict(cuts=clips), windows, repair_ids)
                            if old_gain != gain or any(c["source_db"] != p["source_db"] for c, p in zip(clips, old)):
                                raise ValueError("指定原拍摄段重剪不能改动整段原声或全片配乐")
                        number = cut_edition(folder, revision, 'plan', stamp)
                        cuthistory.lock_plan(folder, stamp, revision, number, answer, changes)
                        media_item(queue.data, delivery, 'finecut', 'plan', stamp, '13 剪辑稿')
                        receipt = folder/"encoded.json"
                        encoded = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
                        if not (candidate.is_file() and encoded.get("plan")==stamp and
                                encoded.get("sha256")==file_sha256(candidate)):
                            render(queue.data,inputs,[dict(text=answer["reply"],edits=edits),*changes],candidate,dialogue,
                                   **({'copy_picture':folder/'final.mp4'} if audio_only else {}))
                            encoded = dict(plan=stamp, sha256=file_sha256(candidate))
                            write_atomic(receipt, canonical(encoded))
                        digest = encoded["sha256"]
                        cuthistory.save(folder, candidate, digest=digest)
                        windows = movie_spans(queue.data, inputs, actual_changes, dialogue)
                        rendered = [dict(segment=sid, out0=start, out1=end) for sid, start, end in windows]
                        cuthistory.lock_movie(folder, digest, stamp, dict(clips=rendered),
                                              dict(clips=clips, gain=gain, dialogue=sorted(dialogue)))
                        from .bundledfinecut import episode_min_final_seconds
                        minimum = episode_min_final_seconds(queue.data, delivery)
                        if locked and retry and plan_stamp(context["上版剪辑表"]) == stamp:
                            finding = accept_last_cut(queue.data, delivery, candidate, folder, revision, minimum,
                                                      retry, context.get("revisions"))
                            cuthistory.record_review(folder, digest, stamp, "待交片", finding)
                            write_atomic(prior_file, canonical(dict(published=revision, plan=answer)))
                            break
                        if audio_only:
                            from .videoreview import validate_movie_delivery
                            validate_movie_delivery(candidate, minimum, True)
                            cut_edition(folder, revision, 'movie', file_sha256(candidate))
                            finding=dict(inheritedFrom=last,videoStream='copy',audio='已核验音轨及片长，未试听')
                            cuthistory.record_review(folder, digest, stamp, "待交片", finding)
                            write_atomic(prior_file,canonical(dict(published=revision,plan=answer)))
                            break
                        if inherited:
                            spans = {sid:dict(start=start,end=end) for sid,start,end in windows}
                            affected=repair_ids|{op['segment'] for change in pending_changes for op in change['edits'] if op['segment']}
                            context.update(inheritedFrom=last,reviewWindows=[spans[s] for s in spans if s in affected],
                                           directorChanges=pending_changes,clips=[c for c in inputs['clips'] if c['segment'] in affected],
                                           script={'shootingSegments':[r for r in script.get('shootingSegments',[]) if r['id'] in affected]})
                        from .videoreview import executed_edit
                        scope = {c["segment"] for c in context["clips"]}
                        execution = executed_edit(inputs, clips, dict(clips=rendered, bgm_gain_db=gain),
                                                  [i for i,c in enumerate(clips) if c["segment"] in scope])
                        finding = verify_movie(
                            queue.data,
                            delivery,
                            folder/"rendering.mp4",
                            folder/"成片复核",
                            dict(
                                context,
                                editingPlan=answer, execution=execution, cutRevision=revision, minFinalSeconds=minimum, requireAudio=True,
                                protectedDialogue=sorted(dialogue),
                            ),
                        )
                        if retry and finding.get("effectiveCount") == LIMIT:
                            finding["remainingIssues"] = dict(reason=retry, revisions=context.get("revisions"))
                        cuthistory.record_review(folder, digest, stamp, "待交片", finding)
                        write_atomic(prior_file,canonical(dict(published=revision,plan=answer)))
                        break
                    except FeedbackMismatch as exc:
                        cuthistory.save(folder, candidate, "需返修", str(exc), digest=digest, plan_id=stamp,
                                        review=dict(review=exc.independent_review, decision=dict(
                                            action="revise", reason=str(exc), revisions=exc.revisions)))
                        if number == LIMIT:
                            finding = accept_last_cut(queue.data, delivery, candidate, folder, revision, minimum,
                                                      str(exc), exc.revisions, exc.independent_review)
                            cuthistory.record_review(folder, digest, stamp, "待交片", finding)
                            write_atomic(prior_file, canonical(dict(published=revision, plan=answer)))
                            break
                        feedback = {"上版具体修改意见": str(exc), "上版剪辑表": answer}
                        if exc.revisions:
                            feedback["revisions"] = exc.revisions
                        write_atomic(feedback_path, canonical(dict(revision=revision, feedback=feedback)))
                        if attempt:
                            raise FinecutRevisionPending(str(exc)) from exc
                        context.update(feedback)
            cuthistory.save(folder, folder/"rendering.mp4", "待交片", cuthistory.note_for(finding))
            queue.check_dispatch(delivery)
            review = {"finalReview":finding} if isinstance(finding,dict) else {"feedbackReview":finding} if finding else {}
            work = folder/media.WORK
            if (work/media.LEDGER).is_file():
                frozen = media.freeze(work, audio_only=isinstance(finding, dict) and finding.get("videoPacketsUnchanged"))
                receipt = dict(status(folder), state="已出片", published=revision, endedAt=time.time(), **review)
                media.stage_publication(folder, folder/"rendering.mp4", receipt, frozen)
                media.finish_publication(folder)
                media.finish_cleanup(folder)
            else:
                (folder/"rendering.mp4").replace(folder/"final.mp4")
                cuthistory.save(folder, folder/"final.mp4", "已交片", cuthistory.note_for(finding))
                record("已出片", published=revision, **review)
    except FinecutRevisionPending as exc:
        record("按专家意见继续返修", published=last, action=str(exc))
    except PollInterrupted:
        if queue.is_ended(delivery):
            record("已结束", published=last, action="已结束制作")
        else:
            record("等待恢复精剪", published=last)
    except MediaSubmissionUnknown as exc:
        if queue.is_ended(delivery):
            record("已结束", published=last, action="已结束制作")
        else:
            record("精剪待恢复", error=str(exc)[:500], published=last)
    except (MediaCallError, MusicMixError, TimeoutError, ConnectionError, subprocess.TimeoutExpired) as exc:
        if queue.is_ended(delivery):
            record("已结束", published=last, action="已结束制作")
        else:
            tries = previous.get("retries", 0) + 1 if previous.get("revision")==revision else 1
            record("等待自动重试", error=str(exc)[:500], retries=tries, retryAt=time.time()+min(300, 10*2**min(tries,5)), published=last)
    except (OSError,ValueError,subprocess.SubprocessError,StopIteration) as exc:
        if queue.is_ended(delivery):
            record("已结束", published=last, action="已结束制作")
        else:
            record("修改受阻",error=str(exc)[:500],published=last)
