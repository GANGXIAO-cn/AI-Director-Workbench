"""Review actual timestamped frames with the episode's existing image-capable expert."""
import io
import json
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw
from jsonschema import validate

from .production_steps import step
from .executors.base import supports_images, ExecRequest
from .storage import canonical, file_sha256, write_atomic


STORY_REVIEW = (
    "按播放顺序先看整体，用一句话说明普通观众看到什么事、结果怎样。大体通顺就通过，不逐帧挑错，"
    "不把每个分镜动作当成验收清单。仅在故事看不懂时回查对应画面和前后接点。"
    "采样间没看到的瞬间不能据此判定缺失。道具位置微差、动作力度、表情和节奏偏好不单独返修。"
    "只有核心情节被看错、确实缺失或前后接不上，且现有剪法和上下文无法交代时才考虑返修。"
    "须说明观众会误解什么，不能把局部细节自行升级成核心情节。保留导演明确要求和锁定对白。"
)

FRAME_ONLY_REVIEW = (
    "原声未核实。本轮只提供画面，没有提供原声。即使文件有音轨也不能证明听过。"
    "禁止根据嘴型、口型、字幕或画面推断漏词、错词、缺失原声，禁止据此要求改词或重拍。"
    "只对实际可见、影响关键情节且无法通过剪辑解决的缺陷提出局部返工。"
)

FRAME_ONLY_VERDICT = FRAME_ONLY_REVIEW + (
    "独审有违反此限制的意见时，保留记录但不得据此派重拍。局部返工须填 reworkBasis=visual，"
    "写明拍到的核心情节缺陷、镜号和可见事实。仅有声音疑问时按实际画面裁决，"
    "采用或采用并附剪点填 none，不要求重拍。用中文说明理由。\n"
)

SEGMENT_REVIEW = STORY_REVIEW + (
    "按整集故事判断这一段。episodeOutcomes 是采用剧本中其他段的预期结果，只用来理解前因后果，不能当作已拍到的画面。"
    "先看本段给故事带来了什么新变化。假如观众没认出某个细节，整集里谁做了什么、为什么、结果怎样，会被理解错吗？"
    "若主要事件和结果仍清楚，就采用。前文已交代的事实，结尾再用道具、姿势或表情呼应，即使呼应没看清，也只给精剪留建议。"
    "本段目的（purpose）、末镜、观看重点（attention）和结束状态都不能单独把一个细节变成必拍的核心事件。"
    "若本段首次交代后续行动依赖的关键原因或规则，画面却明确演成相反结果，不能靠后段剧本替画面补齐。"
    "保留导演明确指定的必看内容和锁定对白。"
)


def state_frame(video, directory, seconds, usable_start=0, usable_end=None):
    """Export one original frame with its source time; it is a candidate for later binding."""
    video = Path(video)
    data = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_frames",
            "-show_entries",
            "frame=best_effort_timestamp_time:stream=start_time,duration",
            "-of",
            "json",
            str(video),
        ]
    )
    info = json.loads(data)
    times = [float(f["best_effort_timestamp_time"]) for f in info["frames"]]
    stream = info["streams"][0]
    end = (float(stream.get("start_time", 0)) + float(stream["duration"])
           if stream.get("duration") not in (None, "N/A") else (times[-1] if times else 0))
    if not times or not times[0] <= seconds <= end:
        raise ValueError("状态图时间必须位于实际画面范围内")
    indices = [i for i,t in enumerate(times) if usable_start <= t and (usable_end is None or t <= usable_end)]
    if not indices:
        return None
    index = min(indices, key=lambda i: abs(times[i] - seconds))
    name = f"state-frame-{index}.png"
    cached = directory / (name + ".json")
    if cached.is_file() and (directory / name).is_file():
        record = json.loads(cached.read_bytes())
        if record["sourceHash"] == file_sha256(video) and record[
            "imageHash"
        ] == file_sha256(directory / name):
            return record
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(video),
            "-map",
            "0:v:0",
            "-vf",
            f"select=eq(n\\,{index})",
            "-frames:v",
            "1",
            "-c:v",
            "png",
            "-f",
            "image2pipe",
            "pipe:1",
        ]
    )
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("该时间未取得可用原帧")
    name = f"state-frame-{index}.png"
    write_atomic(directory / name, raw)
    record = dict(
        file=name,
        sourceVideo=video.name,
        sourceHash=file_sha256(video),
        frame=index,
        seconds=times[index],
        imageHash=file_sha256(directory / name),
        status="待绑定",
    )
    write_atomic(directory / (name + ".json"), canonical(record))
    return record


def frame_sheets(video, directory, *, whole_movie=False):
    info = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type",
                "-of",
                "json",
                str(video),
            ]
        )
    )
    duration = float(info["format"]["duration"])
    # A 45 s generation can include the boundary frame (1/24 s), plus container rounding.
    if not duration > 0 or (duration > 45 + 1/24 + .001 and not whole_movie):
        raise ValueError("试审入口仅接收单个不超过 45 秒的生成段")
    width, height = 224, 280
    interval = max(0.24, duration / 160) if whole_movie else 0.24
    filt = (
        rf"select=isnan(prev_selected_t)+gte(t-prev_selected_t\,{interval}),"
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,showinfo"
    )
    proc = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "info",
            "-i",
            str(video),
            "-map",
            "0:v:0",
            "-vf",
            filt,
            "-fps_mode",
            "vfr",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    times = [
        float(v)
        for v in re.findall(rb"\bn:\s*\d+.*?pts_time:([\d.eE+-]+)", proc.stderr)
    ]
    stride = width * height * 3
    if not times or len(times) * stride != len(proc.stdout):
        raise ValueError("无法对应实际解码的帧与时间")
    paths = []
    for start in range(0, len(times), 16):
        sheet = Image.new(
            "RGB",
            (4 * width, ((min(16, len(times) - start) + 3) // 4) * (height + 20)),
            "black",
        )
        draw = ImageDraw.Draw(sheet)
        for index, t in enumerate(times[start : start + 16], start):
            x, y = (index - start) % 4 * width, (index - start) // 4 * (height + 20)
            frame = Image.frombytes(
                "RGB",
                (width, height),
                proc.stdout[index * stride : (index + 1) * stride],
            )
            sheet.paste(frame, (x, y))
            draw.text((x + 5, y + height + 2), f"{t:.3f} s", fill="white")
        path = directory / f"frames-{start//16+1}.jpg"
        buffer = io.BytesIO()
        sheet.save(buffer, format="JPEG", quality=86)
        from .finecutmedia import generating
        with generating(path):
            write_atomic(path, buffer.getvalue())
        paths.append(path)
    return info, times, paths


def _same_review_brief(previous, current):
    prev = dict(previous)
    curr = dict(current)
    prev.pop("future", None)
    curr.pop("future", None)
    prev.pop("pictureSets", None)
    curr.pop("pictureSets", None)
    if prev == curr:
        return True
    # Preserve completed reviews on resume when the original brief predates these fields.
    for key in ("purpose", "omit", "episodeOutcomes"):
        if key not in prev and key in curr:
            curr.pop(key)
    if isinstance(prev.get("shots"), list) and isinstance(curr.get("shots"), list):
        if len(prev["shots"]) == len(curr["shots"]) and all("attention" not in s for s in prev["shots"]):
            curr["shots"] = [{k: v for k, v in s.items() if k != "attention"} for s in curr["shots"]]
    return prev == curr


def visual_review(
    video: Path, directory: Path, executor, slot, connection, brief, source_images=(), receipt_name="visual-review.json"
):
    from .mediarequests import request_lock
    with request_lock(directory / 'work', 'video_review'):
        return _visual_review(video, directory, executor, slot, connection, brief, source_images, receipt_name)


def _visual_review(
    video: Path, directory: Path, executor, slot, connection, brief, source_images=(), receipt_name="visual-review.json"
):
    if not supports_images(executor, slot.get("model")):
        raise ValueError("本集评审连接没有图像输入能力")
    digest = file_sha256(video)
    receipt = directory / receipt_name
    evidence = {"sha256": digest, "expert": slot, "brief": brief}
    if receipt.exists():
        saved = json.loads(receipt.read_bytes())
        previous = dict(saved["evidence"])
        if (
            previous.get("sha256") == digest
            and previous.get("expert") == slot
            and _same_review_brief(previous.get("brief", {}), brief)
        ):
            return saved
        raise ValueError("已有评审对应其他输入，请使用新的试审目录")
    work = directory / "work"
    work.mkdir(parents=True, exist_ok=True)
    media, times, images = frame_sheets(video, work)
    duration = float(media["format"]["duration"])
    props = {
        "decision": {"type": "string", "enum": ["采用", "采用并附剪点", "局部返工"]},
        "reason": {"type": "string"},
        "observations": {"type": "array", "items": {"type": "string"}},
        "usableStart": {"type": "number"},
        "usableEnd": {"type": "number"},
        "localChange": {"type": "string"},
    }
    if brief.get("shots"):
        props["affectedShots"] = {"type": "array", "items": {"type": "integer"}}
    props["stateSecond"] = {"type": ["number", "null"]}
    if source_images:
        props["join"] = {"type": "string", "enum": ["可直接剪", "调整剪点可用", "关键承接失败"]}
        props["cutAdvice"] = {"type": "string"}
    if brief.get("future"):
        fields = dict(
            target={"type": "string"},
            slot={"type": "integer"},
            note={"type": "string"},
            seconds={"type": "number"},
        )
        props["carryForward"] = {
            "type": "array",
            "items": dict(
                type="object",
                properties=fields,
                required=list(fields),
                additionalProperties=False,
            ),
        }
    schema = {
        "type": "object",
        "properties": props,
        "additionalProperties": False,
        "required": list(props),
    }
    prompt = (
        "请作为本集独立评审审这一段真实素材，中文回答。图片按原片实际时间排列，时间印在帧下。"
        + SEGMENT_REVIEW +
        "允许省略过程（omit）。镜头信息只辅助定位问题。"
        "能通过调整入点、出点保住必需动作就采用并附剪点。"
        "判返工前，先按观察到的时间尝试提前收尾或剪掉中间多余动作。若足以保留关键反应和剧情，"
        "给出可用区间与剪法；若仍须返工，在 reason 里说清观众会看错哪件核心事件、这会怎样改变对整集的理解、为何剪辑也救不了，"
        "不要把不影响成片理解的细节差异打包进 localChange。"
        + FRAME_ONLY_REVIEW +
        "只能判断画面，这次没有向你发送声音。不得通过嘴型推断台词说完或推荐截短剧本对白。没有实测的对白起止时，有对白分段建议保留整段连续原速原声。区分剧本要求和实拍观察。"
        "只有剪辑也救不了核心剧情才建议局部返工，指出需要替换的一句话。通过时 localChange 留空。"
        "usableStart/End 为相对原片秒数，完全无可用范围填 0、0。"
        f"原片 {duration} 秒。若保留至片尾，usableEnd 可直接填此秒数。剧本、分镜及当前段要求：\n" + json.dumps(brief, ensure_ascii=False)
    )
    if brief.get("shots"):
        prompt += " 局部返工须在 affectedShots 填本段分镜顺序（从1起），在 reason 写实际时间区间与可见缺陷。"
    prompt += " 指出后段可引用的清晰状态帧时间 stateSecond，无合适画面填 null。"
    if brief.get("future"):
        prompt += (
            "对照 future 里的后段要求，看本段真实画面是否产生必须继承的道具状态。"
            "有明确需要才填 carryForward，给目标段、目标图片位、可见该状态的准确原帧秒数、局部参考指令。"
            f"pictureSet 为 pictureSets 从 1 起的组号，组内顺序即图片位。planned 是已绑定的来源和图位。只补尚未覆盖的状态，避开已占用图位和受保护的图。追加从首个空位连续编号，最多 {brief.get('maxImages',9)} 张。无需补图填空列表。"
        )
    if source_images:
        prompt += (
            f" 前 {len(source_images)} 张联系表来自来源段，顺序及各段张数见 continuity；其后是本段。"
            "核对两段实际画面的出入点、物品状态和运动，给出具体剪接秒数及依据。叙事可剪即可。"
            "关键承接失败只在不能通过剪辑交代剧情时使用；这种情况下 decision 选局部返工。"
        )
    from .mediarequests import run_call
    req = ExecRequest(
        "video-trial-" + digest[:16],
        "video_review",
        "review",
        prompt,
        schema,
        "ephemeral",
        work,
        slot.get("model"),
        slot.get("effort"),
        images=[*source_images, *images], independent_review=True,
        connection=connection,
    )
    step("独立评审正在审本版视频")
    result, _ = run_call(
        executor,
        req,
        error_prefix="独立评审调用失败：",
        unknown_message="独立审片请求结果未知，已停止自动重试；手动恢复可重新提交未完成审片，保留现有视频",
    )
    reply = result.structured
    validate(reply, schema)
    if brief.get("shots"):
        shots_n = len(brief["shots"])
        deduped = list(dict.fromkeys(reply["affectedShots"]))
        if any(not (1 <= n <= shots_n) for n in deduped):
            raise ValueError(f"受影响镜号超出范围（本段共 {shots_n} 镜）")
        reply["affectedShots"] = deduped
    if brief.get("shots") and (reply["decision"]=="局部返工" or reply.get("join")=="关键承接失败") and (not reply["affectedShots"] or not reply["localChange"].strip()):
        raise ValueError("局部返工缺少镜号或具体改法")
    start, end = reply["usableStart"], reply["usableEnd"]
    # A millisecond label can round the exact end up. Store the real endpoint
    # so downstream extraction and trimming never receive an out-of-range time.
    labelled_end = float(f"{duration:.3f}")
    if not (0 <= start <= end and (end <= duration or end == labelled_end)):
        raise ValueError(f"审片可用区间 {start}–{end} 秒无效，实际素材范围为 0–{duration} 秒")
    if end > duration:
        for key in ("usableStart", "usableEnd", "stateSecond"):
            if reply[key] == labelled_end:
                reply[key] = duration
        for carry in reply.get("carryForward", []):
            if carry["seconds"] == labelled_end:
                carry["seconds"] = duration
        if reply["usableStart"] > duration:
            raise ValueError(f"审片入点 {start} 秒超过片尾 {duration} 秒")
    if reply["decision"] != "局部返工" and reply["usableStart"] >= reply["usableEnd"]:
        raise ValueError("独立评审没有给出可采用的画面区间")
    if (
        reply["stateSecond"] is not None
        and not reply["usableStart"] <= reply["stateSecond"] <= reply["usableEnd"]
    ):
        reply["stateSecond"] = None
    record = dict(
        evidence=evidence,
        media=media,
        frameTimes=times,
        visualReview=reply,
        audioReview="原声未核实",
        session=result.session_id,
    )
    write_atomic(receipt, canonical(record))
    return record


class MediaCallError(RuntimeError):
    """The selected executor did not return a result."""


class MediaSubmissionUnknown(MediaCallError):
    """No safe automatic resubmission or remote retrieval is available."""


def _review_image_copy(path, cache_dir, digest):
    """Return an original-resolution JPEG review copy for non-JPEG images without touching originals."""
    source_path = Path(path)
    try:
        raw_size = source_path.stat().st_size
    except OSError:
        return source_path
    cached = cache_dir / f"{digest[:16]}.jpg"
    if cached.is_file():
        return cached
    try:
        with Image.open(source_path) as source:
            if source.format == "JPEG":
                return source_path
            if source.mode in ("RGBA", "LA") or (source.mode == "P" and "transparency" in source.info):
                rgba = source.convert("RGBA")
                rgb = Image.new("RGB", rgba.size, (255, 255, 255))
                rgb.paste(rgba, mask=rgba.split()[3])
            else:
                rgb = source.convert("RGB")
            out = io.BytesIO()
            save_opts = dict(format="JPEG", quality=92, optimize=True)
            if source.info.get("icc_profile"):
                save_opts["icc_profile"] = source.info["icc_profile"]
            rgb.save(out, **save_opts)
            compressed = out.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return source_path
    if len(compressed) >= raw_size:
        return source_path
    cache_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(cached, compressed)
    return cached


def media_verdict(data, delivery, role, purpose, folder, prompt, schema, images=()):
    from .mediarequests import request_lock
    with request_lock(folder, purpose):
        return _media_verdict(data, delivery, role, purpose, folder, prompt, schema, images)


def _media_verdict(data, delivery, role, purpose, folder, prompt, schema, images=()):
    from .videosegment import episode_expert
    from .storage import sha256_bytes
    stage = "finecut" if purpose.startswith("finecut_") else "package"
    executor, slot, connection, _ = episode_expert(data, delivery, role, stage)
    facts = None
    if role == 'expert':
        from .expertrules import media_context, check_media_hold
        check_media_hold(data,delivery)
        facts = media_context(data, delivery, stage)
        if facts:
            prompt = json.dumps(facts, ensure_ascii=False) + '\n' + prompt
    image_hashes = [file_sha256(p) for p in images]
    basis = sha256_bytes(canonical([slot, prompt, schema, image_hashes]))
    path = folder / (purpose + ".json")
    if path.is_file():
        saved = json.loads(path.read_bytes())
        if saved.get("basis") == basis:
            return saved
        if purpose == "continuity_resolution" and "windowQuotes" in schema["properties"]:
            # A decision made before the per-window field must not be commissioned twice.
            from .reworkwindows import JOIN_GUIDANCE
            fields = dict(schema["properties"])
            fields.pop("windowQuotes")
            required = [k for k in schema["required"] if k != "windowQuotes"]
            prior = [slot, prompt.replace(JOIN_GUIDANCE, "", 1),
                     dict(schema, properties=fields, required=required), image_hashes]
            if saved.get("basis") == sha256_bytes(canonical(prior)):
                return saved
        if purpose == "video_decision" and FRAME_ONLY_VERDICT in prompt:
            # Keep exact old evidence. Its quote and audio claims still go through
            # the current decision checks before any edit can be commissioned.
            from .reworkwindows import GUIDANCE
            prior_fields = dict(schema["properties"])
            prior_prompt = prompt
            for field, sentence in (("windowQuotes", GUIDANCE), ("reworkBasis", FRAME_ONLY_VERDICT)):
                prior_fields.pop(field, None)
                prior_prompt = prior_prompt.replace(sentence, "", 1)
                prior = [slot, prior_prompt, dict(schema, properties=prior_fields), image_hashes]
                if saved.get("basis") == sha256_bytes(canonical(prior)):
                    return saved
    folder.mkdir(parents=True, exist_ok=True)
    if facts:
        write_atomic(folder/(purpose+'-rule-input.json'),canonical(dict(basis=basis,prompt=prompt)))
    if images and not supports_images(executor, slot.get("model")):
        raise ValueError("本集独立评审无法读取成片画面")
    labels = {"prompt_confirmation":"专家正在确认本轮返工提示词", "prompt_scope":"专家正在定位本轮返工镜头",
              "continuity_resolution":"专家正在确定缺少承接帧时的接法",
              "video_decision":"专家正在决定采用、剪辑或重拍", "finecut_plan":"写稿 AI 正在拟剪辑表",
              "finecut_review":"独立评审正在看成片画面", "finecut_decision":"专家正在决定是否交片"}
    if purpose in labels:
        step(labels[purpose])
    from .mediarequests import run_call
    # Apply transport instructions only after matching the original receipt.
    if getattr(executor, "strict_schema", False):
        fields = schema.get("properties", {})
        if purpose == "video_decision":
            prompt += ("\n回包须填写格式中列出的全部字段。无返工镜号或后段补图建议填 []，"
                       "无局部改法或剪点备注填空字符串，沿用独审时段的起止时间填 null。")
        elif purpose == "prompt_confirmation" and "repairShots" in fields:
            prompt = ("严格格式下“无需填写”指保留空数组。确认提交时 repairShots 和 shotEdits 均填 []，"
                      "退回补修时两项须逐镜对应，只填本轮允许补修的镜头。" + prompt)
        elif purpose == "finecut_decision" and "revisions" in fields:
            prompt = ("采用时 revisions 填 []。返修时逐项填写 change、segment、start 和 end，"
                      "按段定位时未用的时间填 null，按成片时间定位时未用的段号填 null。" + prompt)
    review_images = [_review_image_copy(p, folder / "review-copies", h) for p, h in zip(images, image_hashes)]
    req = ExecRequest(
        purpose + "-" + basis[:16],
        purpose,
        "review" if role == "review" else "draft",
        prompt,
        schema,
        "ephemeral",
        folder,
        slot.get("model"),
        slot.get("effort"),
        images=review_images,
        connection=connection,
        independent_review=role == "review",
    )
    result, req_attempt = run_call(
        executor,
        req,
        error_prefix=purpose + " 调用失败：",
        unknown_message=purpose + " 请求结果未知，已停止自动重试；保留视频与已有审片意见",
    )
    from jsonschema import ValidationError
    try:
        validate(result.structured, schema)
    except ValidationError as exc:
        raise ValueError("评审或决定格式错误："+exc.message) from exc
    record = dict(basis=basis, role=role, selection=slot, result=result.structured,
                  attempt=req_attempt, receiptFile=f"api-dispatch-{req_attempt}.json")
    if stage=="finecut":
        from .filmconversation import keep_previous_reply
        keep_previous_reply(path)
    write_atomic(path, canonical(record))
    return record


def decision_schema(options):
    fields = dict(action={"enum":options}, reason={"type":"string","minLength":1})
    return dict(type="object",properties=fields,required=list(fields),additionalProperties=False)


def finecut_decision_schema(options, segments=None):
    item_props = dict(
        change={"type": "string", "minLength": 1},
        segment={"type": ["string", "null"], **({"enum": [*segments, None]} if segments else {})},
        start={"type": ["number", "null"]},
        end={"type": ["number", "null"]},
    )
    revision_item = dict(type="object", properties=item_props, required=["change"], additionalProperties=False)
    fields = dict(
        action={"enum": options},
        reason={"type": "string", "minLength": 1},
        revisions={"type": "array", "items": revision_item},
    )
    return dict(type="object", properties=fields, required=["action", "reason"], additionalProperties=False)


def validate_movie_delivery(movie, minimum, require_audio):
    """Check the encoded streams before recording an effective movie or inheriting a review."""
    from .filmedit import probe
    media = probe(movie)
    streams = {s["codec_type"]:s for s in media["streams"]}
    if "video" not in streams:
        raise ValueError("成片缺少视频轨")
    duration = float(streams["video"].get("duration") or media["format"]["duration"])
    if not (duration > 0 and duration >= minimum):
        raise ValueError(f"成片片长 {duration:.3f} 秒，未达到交付要求 {minimum} 秒")
    if require_audio and "audio" not in streams:
        raise ValueError("成片缺少交付所需的音轨")
    maps = ["-map", "0:v:0"]
    if require_audio:
        maps.extend(["-map", "0:a:0"])
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(movie),
                    *maps, "-f", "null", "-"], check=True, capture_output=True, timeout=600)


def accept_last_cut(data, delivery, movie, work, revision, minimum, reason, revisions=None, review=None):
    """A revision request cannot open a fourth plan. Keep the verdict and validate
    the deliverable even when feedback was given before the regular movie check.
    """
    from .effectiveversions import LIMIT, cut_edition
    from .expertrules import media_item
    validate_movie_delivery(movie, minimum, True)
    digest = file_sha256(movie)
    count = cut_edition(work, revision, "movie", digest)
    media_item(data, delivery, 'finecut', 'movie', digest, '13 候选成片')
    return dict(video=digest, effectiveCount=count, planCount=LIMIT, review=review,
                remainingIssues=dict(reason=reason, revisions=revisions),
                decision=dict(action="adopt", reason="已达到三份有效剪辑稿，按上限交片。遗留意见：" + reason))


def executed_edit(inputs, cuts, timeline, indices):
    """Pair selected source versions with the rendered intervals, limited to reviewed cuts."""
    sources = {c["segment"]:c.get("sha256") for c in inputs["clips"]}
    clips = []
    for i in indices:
        cut = cuts[i]
        row = timeline["clips"][i]
        clips.append(dict(segment=cut["segment"], sha256=sources.get(cut["segment"]),
                          **{k:cut[k] for k in ("start","end","speed","source_db") if k in cut},
                          **{k:row[k] for k in ("out0","out1","src0","src1") if k in row}))
    music = [dict((k,m[k]) for k in ("out0","out1","bgm0","fade_in","fade_out") if k in m)
             for m in timeline.get("music") or []
             if any(m["out0"] < c["out1"] and m["out1"] > c["out0"] for c in clips)]
    return dict(clips=clips, bgmSha256=inputs.get("bgmSha256"), music=music,
                gain=timeline.get("bgm_gain_db"), audio="未试听成片音频")


def verify_movie(data, delivery, movie, folder, context, *, final_round=False):
    folder.mkdir(exist_ok=True, parents=True)
    digest = file_sha256(movie)
    from .expertrules import media_item
    evidence = folder / "frames.json"
    frames = json.loads(evidence.read_bytes()) if evidence.exists() else {}
    windows=context.get('reviewWindows') or []
    if frames.get("video") != digest or frames.get('windows',[])!=windows or not all((folder / name).is_file() for name in frames.get("images", [])):
        if windows:
            from .filmedit import probe
            from .bundledfinecut import feedback_sheet
            media=probe(movie)
            paths=[folder/f'local-{i+1}.jpg' for i in range(len(windows))]
            for window,path in zip(windows,paths):feedback_sheet(movie,window,path)
            times=windows
        else:
            media, times, paths = frame_sheets(movie, folder, whole_movie=True)
        frames = dict(video=digest, media=media, times=times, windows=windows,images=[p.name for p in paths])
        write_atomic(evidence, canonical(frames))
    if not frames.get("images") or float(frames["media"]["format"]["duration"]) <= 0:
        raise ValueError("成片缺少可读画面或有效片长")
    revision = context.get("cutRevision")
    if revision:
        validate_movie_delivery(movie, context.get("minFinalSeconds", 0), context.get("requireAudio", False))
        from .effectiveversions import LIMIT, cut_edition
        number = cut_edition(folder.parent, revision, "movie", digest)
    else:
        number = None
    edition = media_item(data, delivery, 'finecut', 'movie', digest, '13 候选成片')
    if revision and number == LIMIT:
        return dict(video=digest, effectiveCount=number, decision=dict(action="adopt", reason="第三份有效成片按上限采用"))
    material = dict(video=digest, duration=frames["media"]["format"]["duration"], context=context, audio="未试听音频")
    if edition:
        material["currentResult"] = edition
    protected = context.get("protectedDialogue") or context.get("dialogue") or []
    dialogue_note = (
        f"注意：以下分段含剧本对白且无实测台词起止，必须保留整段原速原声，不得要求按视觉剪点裁切或截短：{'、'.join(protected)}。"
        if protected
        else ""
    )
    reviewer = media_verdict(data, delivery, "review", "finecut_review", folder,
        "独立返看成片采样画面。按本次提供的全片或局部范围判断。"
        + STORY_REVIEW
        + dialogue_note
        + "故事通顺选 pass。确需修复核心情节才选 revise，在 reason 指明实际观察和秒数。音频未试听。"+json.dumps(material,ensure_ascii=False),
        decision_schema(["pass","revise"]), [folder/p for p in frames["images"]])
    from .videosegment import episode_expert
    expert_exec, expert_slot, _, _ = episode_expert(data, delivery, "expert", "finecut")
    expert_images = [folder/p for p in frames["images"]] if supports_images(expert_exec, expert_slot.get("model")) else []
    seg_ids = list(dict.fromkeys(
        c["segment"] for c in (context.get("cuts") or context.get("clips") or [])
        if isinstance(c, dict) and isinstance(c.get("segment"), str)
    ))
    expert_context = {k:v for k,v in context.items() if k not in ("script","上版剪辑表")}
    if "execution" in context:
        expert_context.pop("editingPlan", None)
        expert_context.pop("clips", None)
        expert_context.pop("cuts", None)
    decision = media_verdict(data, delivery, "expert", "finecut_decision", folder,
        "你是本集精剪交片的最终拍板专家。" + STORY_REVIEW +
        "以本次实际执行的剪辑表、采用片段、输出时间及配乐记录为准。音频未试听，不能凭剪辑参数推断听感。结合独立评审意见"
        + ("与附带的成片采样画面" if expert_images else "")
        + "，独立评定采用交片（adopt）或返修剪辑（revise）。独立评审仅作参考，不得盲目全盘接受："
        "你有权直接否定独立评审的返修建议。整体能看懂就选 adopt。只有核心情节受损且能用本阶段的具体剪法修好才选 revise，不为无法改善的地方反复改剪。"
        "确需返修选 revise 时，只写明你独立认定的具体剪点修改意见，并在 revisions 数组逐项填成片时间（start/end 秒）或明确段号（segment）及改法（change），不混入未采纳的独审意见。"
        + dialogue_note
        + json.dumps([dict(material, context=expert_context),reviewer["result"]],ensure_ascii=False),
        finecut_decision_schema(["adopt","revise"], seg_ids or None), expert_images)
    if decision["result"]["action"] == "revise":
        from .bundledfinecut import FeedbackMismatch
        raise FeedbackMismatch(
            decision["result"]["reason"],
            revisions=decision["result"].get("revisions"),
            independent_review=reviewer["result"],
        )
    return dict(video=digest,review=reviewer["result"],decision=decision["result"],audio="未试听音频")


def pick_source_time(data, delivery, folder, report, note, progress_label="专家正在选承接帧"):
    """Select a source frame for this particular prop, including late-added dependencies."""
    from .videosegment import episode_expert
    from .storage import sha256_bytes

    executor, slot, connection, _ = episode_expert(data, delivery)
    times = report["frameTimes"]
    verdict = report["visualReview"]
    times = [t for t in times if verdict["usableStart"] <= t <= verdict["usableEnd"]]
    if not times:
        return None
    digest = sha256_bytes(canonical([report["evidence"]["sha256"], times, note, slot]))
    cache = folder / "expert" / ("state-" + digest + ".json")
    if cache.exists():
        return json.loads(cache.read_bytes())["seconds"]
    schema = dict(
        type="object",
        properties={"seconds": {"type": ["number", "null"]}},
        required=["seconds"],
        additionalProperties=False,
    )
    work = folder / "expert" / ("pick-" + digest[:12]) / "work"
    work.mkdir(parents=True, exist_ok=True)
    images = sorted(
        (folder / "expert/work").glob("frames-*.jpg"),
        key=lambda p: int(p.stem.split("-")[-1]),
    )
    req = ExecRequest(
        "state-" + digest[:16],
        "video_state",
        "review",
        "从真实帧中选择最能看清这个状态的一帧；填图上标的秒数。"
        + "看不清填 null。可用时间："
        + str(times)
        + "。后段需要："
        + note,
        schema,
        "ephemeral",
        work,
        slot.get("model"),
        slot.get("effort"),
        images=images,
        connection=connection,
    )
    from .mediarequests import request_lock, run_call
    with request_lock(work, "video_state"):
        step(progress_label)
        result, _ = run_call(
            executor,
            req,
            error_prefix="无法核对来源状态帧：",
            unknown_message="承接状态帧选择请求结果未知，已停止自动重试；手动恢复可重新提交未完成选帧，保留来源视频",
            retryable_classes=("timeout", "quota", "network"),
        )
    validate(result.structured, schema)
    value = result.structured["seconds"]
    if value is None:
        write_atomic(cache, canonical(dict(seconds=None, note=note)))
        return None
    if min(abs(t - value) for t in times) > 0.01:
        raise ValueError("专家返回的状态时间与实际采样帧不符")
    seconds = min(times, key=lambda t: abs(t - value))
    write_atomic(cache, canonical(dict(seconds=seconds, note=note)))
    return seconds
