"""Independent 5-step Film Breakdown Remake ('拉片模式 · 对标改造') backend engine.

Completely isolated from the 01-13 normal episode pipeline:
  Step 1: Smart video segmentation (deterministic FFmpeg scene + silence detection + NLE manual cut edits)
          -> On confirm, silent background video recognition (2-second breakdown) + initial asset auto-binding
  Step 2: Visual 4x2 Asset & Character Card Wall (auto-bound characters, auto-reused scenes, auto-differentiated props,
          manual replace/keep/remove toggles, and standalone '+ 补角色' for specific segments)
  Step 3: All-image Ref2VA H3 prompt generation (no 9-grid, <= 9 single images/segment, strict label isolation)
  Step 4: Per-segment video generation & independent single-segment regenerate (no AI review loop)
  Step 5: Fine cut with brand large-font captions (default 'brand') + unified 4-platform publishing copy
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import re
import shutil
import subprocess
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from . import finecutmedia as media, fixedvideo, publishing, remakefinecut, remake_catalog, remake_compare, remake_language, remake_progress, spcreative
from .errors import Rejected
from .cloudtask import retry_token
from .storage import canonical, write_atomic

MAX_REF_IMAGES = 9
MIN_SEG_SEC = 4.0
MAX_SEG_SEC = 15.0
DEFAULT_SCENE_THRESHOLD = 0.12
VISION_TIMEOUT_RETRIES = 2

H3_SOUND_TIMING = (
    "For a requested sound or spoken line with a specified time, write its audible onset, source, "
    "and timing into the matching timed beat of detailed_description, alongside the action. "
    "Reflect it consistently in overall_soundscape. State what is heard in the target video directly. "
    "Keep other ambient layers subordinate during that cue. Nonverbal screams are sound effects; "
    "for an actual spoken line use the human speaker ID and <d>[Language] exact words</d>."
)


PUGGY_FIXED_ROLES = [
    {
        "id": "role_milo",
        "name": "MILO",
        "subtitle": "胖橘猫 · 外观和服装以身份原图为准",
        "promptDesc": fixedvideo.description("milo", {}) + " " + fixedvideo.MATCH,
        "vocalRule": "仅喵喵叫，不分配人声编号",
        "noHumanSpeech": True,
    },
    {
        "id": "role_leo",
        "name": "LEO",
        "subtitle": "精瘦棕灰虎斑猫 · 外观和服装以身份原图为准",
        "promptDesc": fixedvideo.description("leo", {}) + " " + fixedvideo.MATCH,
        "vocalRule": "仅喵喵叫，不分配人声编号",
        "noHumanSpeech": True,
    },
    {
        "id": "role_owner",
        "name": "女主人",
        "subtitle": "PUGGY ROOM 独立可选角色",
        "promptDesc": fixedvideo.description("woman", {}),
        "vocalRule": "可选独立角色（按指定场次出场）",
        "noHumanSpeech": False,
    },
]


def _now() -> float:
    return round(time.time(), 3)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def probe_video(path: Path) -> dict[str, Any]:
    """Probe duration, resolution, fps, and audio presence via ffprobe."""
    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    out = subprocess.check_output(cmd, text=True)
    info = json.loads(out)
    v_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    duration = float(info.get("format", {}).get("duration") or v_stream.get("duration") or 0.0)
    fps_raw = v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "30/1"
    try:
        num, den = fps_raw.split("/")
        fps = round(float(num) / max(float(den), 1.0), 2)
    except Exception:
        fps = 30.0
    width = int(v_stream.get("width") or 1080)
    height = int(v_stream.get("height") or 1920)
    return {
        "duration": round(duration, 3),
        "width": width,
        "height": height,
        "fps": fps,
        "hasVideo": bool(v_stream),
        "hasAudio": a_stream is not None,
        "sizeBytes": path.stat().st_size,
        "aspect": "16:9" if width > height else "9:16",
    }


def detect_cuts_and_waveform(
    video_path: Path,
    *,
    duration: float,
    has_audio: bool,
    threshold: float = DEFAULT_SCENE_THRESHOLD,
) -> dict[str, Any]:
    """Deterministic FFmpeg scene-cut + silence detection + normalized waveform peaks."""
    # 1. Scene change detection via ffprobe/ffmpeg showinfo
    scene_cuts: list[float] = []
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-v", "info", "-i", str(video_path),
                "-vf", f"select='gt(scene,{threshold:.3f})',showinfo",
                "-f", "null", "-",
            ],
            capture_output=True, text=True, timeout=120,
        )
        for m in re.finditer(r"pts_time:([0-9]+(?:\.[0-9]+)?)", proc.stderr):
            t = round(float(m.group(1)), 3)
            if 0.3 < t < duration - 0.3:
                scene_cuts.append(t)
    except Exception:
        pass

    # 2. Audio silence detection
    silence_points: list[float] = []
    if has_audio:
        try:
            proc = subprocess.run(
                [
                    "ffmpeg", "-v", "info", "-i", str(video_path),
                    "-af", "silencedetect=noise=-32dB:d=0.25",
                    "-f", "null", "-",
                ],
                capture_output=True, text=True, timeout=60,
            )
            for m in re.finditer(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)", proc.stderr):
                t = round(float(m.group(1)), 3)
                if 0.3 < t < duration - 0.3:
                    silence_points.append(t)
        except Exception:
            pass

    # 3. Build initial 4-15s segments from candidate cuts
    raw_points = sorted(set(scene_cuts))
    boundaries = [0.0]
    for pt in raw_points:
        if pt - boundaries[-1] >= MIN_SEG_SEC:
            boundaries.append(pt)
    if duration - boundaries[-1] < MIN_SEG_SEC and len(boundaries) > 1:
        boundaries[-1] = round(duration, 3)
    else:
        boundaries.append(round(duration, 3))

    # Split any segment longer than MAX_SEG_SEC (15s) cleanly
    final_bounds = [boundaries[0]]
    for end_t in boundaries[1:]:
        cur = final_bounds[-1]
        while end_t - cur > MAX_SEG_SEC:
            # Prefer a silence point near the midpoint if available
            target = cur + min(8.0, (end_t - cur) / 2.0)
            snap = next((s for s in silence_points if cur + MIN_SEG_SEC <= s <= cur + MAX_SEG_SEC - 1.0 and abs(s - target) <= 2.5), None)
            nxt = round(snap if snap is not None else target, 3)
            final_bounds.append(nxt)
            cur = nxt
        final_bounds.append(round(end_t, 3))

    segments = []
    for i in range(len(final_bounds) - 1):
        s0, s1 = final_bounds[i], final_bounds[i + 1]
        seg_id = f"S{i + 1:02d}"
        src = "scene_cut" if s0 in scene_cuts else ("start" if i == 0 else "auto_balance")
        segments.append({
            "id": seg_id,
            "order": i + 1,
            "start": round(s0, 3),
            "end": round(s1, 3),
            "duration": round(s1 - s0, 3),
            "cutSource": src,
            "label": f"段 {i + 1:02d}",
        })

    # 4. Lightweight 64-bar normalized waveform preview (deterministic fallback when silent)
    waveform: list[int] = []
    if has_audio and duration > 0:
        try:
            raw_pcm = subprocess.check_output(
                [
                    "ffmpeg", "-v", "error", "-i", str(video_path),
                    "-ac", "1", "-ar", "4000", "-f", "s16le", "-",
                ],
                timeout=30,
            )
            import struct
            total_samples = len(raw_pcm) // 2
            bars = 64
            step = max(1, total_samples // bars)
            peaks = []
            for b in range(bars):
                chunk = raw_pcm[b * step * 2:(b + 1) * step * 2]
                if not chunk:
                    peaks.append(0)
                    continue
                vals = struct.unpack(f"<{len(chunk)//2}h", chunk)
                peaks.append(max(abs(v) for v in vals))
            mx = max(peaks) or 1
            waveform = [max(8, int(round((p / mx) * 100))) for p in peaks]
        except Exception:
            waveform = []
    if not waveform:
        waveform = [20 + ((i * 37) % 60) for i in range(64)]

    return {
        "threshold": threshold,
        "sceneCuts": scene_cuts,
        "silencePoints": silence_points,
        "waveform": waveform,
        "segments": segments,
    }


def _parse_initial_instructions(instructions: str, segment_ids: list[str]) -> dict[str, Any]:
    """Extract practical role replacement, added role, and prop preference hints from director's Chinese/English text."""
    text = (instructions or "").strip()
    hints: dict[str, Any] = {
        "raw": text,
        "useLeo": bool(re.search(r"\bLEO\b|白猫", text, re.I)),
        "useMilo": bool(re.search(r"\bMILO\b|橘猫", text, re.I)),
        "addOwner": bool(re.search(r"女主人|主人", text)),
        "ownerSegments": [],
        "ownerAction": "",
        "propNotes": [],
        "sceneNote": "",
    }
    if hints["addOwner"]:
        # Match patterns like "第 3、5 段加上女主人..." or "3, 5段"
        m = re.search(r"第?\s*([0-9][0-9\s,，、和与]*)\s*段[^。；;\n]*女主人([^。；;\n]*)", text)
        if m:
            nums = [int(n) for n in re.findall(r"\d+", m.group(1))]
            hints["ownerSegments"] = [f"S{n:02d}" for n in nums if f"S{n:02d}" in segment_ids]
            hints["ownerAction"] = ("女主人" + m.group(2)).strip(" ，,：:")
        else:
            hints["ownerSegments"] = segment_ids[:1]
            hints["ownerAction"] = "女主人自然出现在背景中微笑关注互动"
    for m in re.finditer(r"([^，,。；;\n]{1,12})换成([^，,。；;\n]{1,18})", text):
        src_item, dst_item = m.group(1).strip(), m.group(2).strip()
        if any(k in src_item for k in ("猫", "LEO", "MILO", "角色")):
            continue
        hints["propNotes"].append({"orig": src_item, "target": dst_item})
    m_bg = re.search(r"背景[^，,。；;\n]{0,20}", text)
    if m_bg:
        hints["sceneNote"] = m_bg.group(0).strip()
    return hints


def _two_second_intervals(duration: float) -> list[dict[str, Any]]:
    intervals = []
    t = 0.0
    while t < round(duration, 3):
        t_end = min(duration, t + 2.0)
        intervals.append({
            "t0": round(t, 3),
            "t1": round(t_end, 3),
            "tag": f"00:{t:06.3f}-00:{t_end:06.3f}:",
        })
        t += 2.0
    return intervals


def validate_ref2va_prompt(prompt_text: str, bound_count: int) -> dict[str, Any]:
    """Validate Ref2VA strict label isolation, pure English requirement, and <= 9 single-image cap."""
    errors = []
    if bound_count > MAX_REF_IMAGES:
        errors.append(f"本段绑定单图 {bound_count} 张，超过全能参考上限 {MAX_REF_IMAGES} 张，请精简或拆段")
    if bound_count == 0:
        errors.append("本段未绑定任何参考单图，请检查素材绑定或点击重新生成")
    if "<Video 1>" in prompt_text or "<Video " in prompt_text:
        errors.append("全单图 Ref2VA 不允许引用 <Video N>")
    if re.search(r"[\u4e00-\u9fff]", prompt_text):
        errors.append("提示词中混入了中文字符，H3 提示词须为纯英文")
    # Split out subject_definitions vs rest
    parts = re.split(r"\bsummary\s*:", prompt_text, maxsplit=1)
    if len(parts) == 2 and re.search(r"<Picture\s+\d+>", parts[1]):
        errors.append("标签隔离违规：<Picture N> 只能出现在 subject_definitions，正文只允许写 <Subject N>")
    return {"ok": not errors, "errors": errors, "boundCount": bound_count, "maxImages": MAX_REF_IMAGES}


class RemakeStore:
    """Persistent file-backed store for independent 5-step Remake sessions."""

    def __init__(self, data_root: Path, wb: Any = None):
        self.data_root = Path(data_root)
        self.wb = wb
        self.root = self.data_root / "remake_sessions"
        self.root.mkdir(parents=True, exist_ok=True)
        self._video_workers = set()
        self._sound_workers = set()

    def list_project_library(self, project_id: str) -> list[dict[str, Any]]:
        """Read real project library entries (with blob image URLs) from workbench DB."""
        if not self.wb or not hasattr(self.wb, "library"):
            return []
        try:
            rows = self.wb.library(project_id) or []
        except Exception:
            return []
        out = []
        for r in rows:
            if r.get("status") in ("retired", "rejected"):
                continue
            sha = r.get("sha256") or ""
            if not sha:
                continue
            out.append({
                "id": r.get("id"),
                "name": r.get("name") or "",
                "category": r.get("category") or "other",
                "usage": r.get("usage") or "",
                "sha256": sha,
                "imageUrl": f"/api/blob/{sha}",
            })
        return out

    def _match_library_image(self, library: list[dict[str, Any]], keywords: list[str], category: str | None = None) -> dict[str, Any] | None:
        if not library:
            return None
        kws = [k.lower() for k in keywords if k]
        # Prefer category match + keyword match
        for item in library:
            if category and item.get("category") != category:
                continue
            hay = f"{item.get('name', '')} {item.get('usage', '')}".lower()
            if any(k in hay for k in kws):
                return item
        for item in library:
            hay = f"{item.get('name', '')} {item.get('usage', '')}".lower()
            if any(k in hay for k in kws):
                return item
        return None

    def _match_target_library(
        self,
        library: list[dict[str, Any]],
        *,
        orig: str,
        target: str,
        category: str,
        state_label: str = "",
        extra_hints: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Match project library strictly by target prop/scene and state; never revert an adapted target to orig."""
        if not library:
            return None
        clean_orig = (orig or "").strip()
        clean_target = (target or "").strip()
        clean_state = (state_label or "").strip()
        replaced = bool(clean_target and clean_target.casefold() != clean_orig.casefold())

        if replaced or clean_state:
            primary = clean_target or clean_orig
            if not primary:
                return None
            required = [primary.lower()]
            if clean_state and clean_state.lower() not in primary.lower():
                required.append(clean_state.lower())
            for item in library:
                if category and item.get("category") != category:
                    continue
                hay = f"{item.get('name', '')} {item.get('usage', '')}".lower()
                if all(term in hay for term in required):
                    return item
            for item in library:
                hay = f"{item.get('name', '')} {item.get('usage', '')}".lower()
                if all(term in hay for term in required):
                    return item
            return None

        return self._match_library_image(library, [clean_orig, *(extra_hints or [])], category=category)

    @staticmethod
    def _listed_effort(owner,provider,model,effort):
        if not effort or not hasattr(owner,"_text_catalog"):
            return True
        if provider=="antigravity" and re.search(r"-(?:low|medium|high|xhigh|max)$",model or ""):
            return False
        models=owner._text_catalog().get(provider,{}).get("models",[])
        entry=next((m for m in models if m["id"]==model),None)
        return bool(entry and effort in entry.get("efforts",[]))

    def _effective_models(self, models):
        result = dict(models)
        owner = getattr(self.wb, "parent", self.wb)
        for role, key in (("vision", "visionModel"), ("writing", "promptModel")):
            effort_key = role + "Effort"
            slot = {}
            if result.get(key) in (None, "", "gemini-video", "default-writer"):
                if hasattr(owner, "get_setting"):
                    setting = "remake-default-model" if role == "vision" else "remake-default-writer"
                    slot = owner.get_setting(setting) or {}
                if slot.get("provider"):
                    result[key] = json.dumps([slot["provider"], slot.get("model")], separators=(",", ":"))
            if effort_key not in result:
                effort = result.get("reasoningEffort") or slot.get("effort") or ""
                if effort and hasattr(owner, "validate_selection"):
                    try:
                        provider, model = json.loads(result[key])
                        if not self._listed_effort(owner,provider,model,effort):
                            effort = ""
                    except (Rejected, ValueError, TypeError, KeyError):
                        effort = ""
                result[effort_key] = effort
        return result

    def _resolve_role(self, state, role):
        key = "visionModel" if role == "vision" else "promptModel"
        config = self._effective_models(state.get("models", {}))
        label = "看画面" if role == "vision" else "写文字"
        try:
            provider, model = json.loads(config.get(key, ""))
            executor = self.wb.executors[provider]
        except (AttributeError, KeyError, TypeError, ValueError):
            raise Rejected(f"请为{label}选择已启用的型号（当前选择 {config.get(key) or '为空'}）")
        from .executors.base import supports_images
        try:
            if hasattr(self.wb, "check_role_models"):
                self.wb.check_role_models([dict(provider=provider, model=model)])
            if hasattr(self.wb, "validate_selection"):
                effort = config[role + "Effort"] or None
                self.wb.validate_selection(provider,model,effort)
                if not self._listed_effort(self.wb,provider,model,effort):
                    raise Rejected("该型号未启用所选推理强度，请重新选择")
            if role == "writing" and hasattr(executor,"_profile") and not executor._profile(executor.config(),model)["role"]:
                raise Rejected("所选型号不能写文字")
            if role == "vision" and not supports_images(executor, model):
                raise Rejected("所选连接不能读取全帧拼图")
        except Rejected as exc:
            raise Rejected(f"{label} · {provider} · {model}：{exc}") from exc
        return executor, model

    def _resolve_vision_executor(self, state):
        return self._resolve_role(state, "vision")

    def _model_call(self, state, role, executor, request):
        from .remake_dispatch import dispatch
        return dispatch(self, state, role, executor, request)

    def _recognize_with_model(self, state, clips, progress=None):
        from .executors.base import ExecRequest, film_input_mode
        from .remake_frames import analyze_frames
        from jsonschema import validate, ValidationError

        executor, model = self._resolve_vision_executor(state)
        if not film_input_mode(executor, model):
            raise Rejected("看画面型号必须支持全帧拼图")

        from .remake_dispatch import reading_connection, reading_workdir, recover_legacy_batch
        reader = reading_connection(executor, model)

        def dispatch(prompt, images, work):
            run_id = work.parent.name
            work = reading_workdir(work, reader)
            request = ExecRequest(
                run_id=run_id, purpose="create", kind="draft", prompt=prompt,
                schema=schema, session_mode="ephemeral", workdir=work, model=model,
                images=images, timeout=300, follow_background_receipt=True)
            old = recover_legacy_batch(self,directory,request,len(images)==len(list((directory/"all-frames").glob("sheet-*.jpg"))),reader)
            if old is not None:
                return old
            outcome = self._model_call(state, "vision", executor, request)
            for retry in range(1, VISION_TIMEOUT_RETRIES + 1):
                if outcome.ok or outcome.error_class != "timeout":
                    break
                if progress:
                    progress.retry(sid, retry)
                outcome = self._model_call(state, "vision", executor, request)
            if not outcome.ok and outcome.error_class == "timeout":
                outcome.diagnostic = f"画面分析超时，已自动重试 {VISION_TIMEOUT_RETRIES} 次"
            return outcome

        entity = {"type": "object", "properties": {key: {"type": "string"} for key in
                  ("origName", "visualDesc", "diffDesign", "suggestedReplaceName", "imagePromptEn")}, "required": ["origName", "visualDesc"]}
        beat = {"type": "object", "properties": {key: {"type": "string"} for key in ("action", "sound", "dialogue")},
                "required": ["action", "sound", "dialogue"]}
        props = {"storyTheme": {"type": "string"}, "brief": {"type": "string"},
                 "beats": {"type": "array", "items": beat},
                 **{key: {"type": "array", "items": entity} for key in ("characters", "scenes", "props")}}
        schema = {"type": "object", "properties": props, "required": list(props)}
        if getattr(executor, "name", None) == "codex":
            # Codex validates strict JSON Schema before it looks at the images.
            for obj in (schema, entity, beat):
                obj["additionalProperties"] = False
                obj["required"] = list(obj["properties"])
        combined = {key: {} for key in ("characters", "scenes", "props")}
        segment_entities = {}
        summaries, observations, errors = {}, {}, []
        theme = ""
        segments = {seg["id"]: seg for seg in state["segments"]}
        for sid, clip in clips:
            seg = segments[sid]
            intervals = _two_second_intervals(seg["duration"])
            # The cut filename includes the source revision and exact boundaries.
            directory = self._dir(state["id"]) / "vision_run" / clip.stem
            directory.mkdir(parents=True, exist_ok=True)
            cached = directory / "analysis.json"
            reused = cached.is_file()
            if reused:
                result = json.loads(cached.read_bytes())
            else:
                if progress:
                    progress.segment(sid, "running")
                source = Path(state["video"]["path"])
                known = {k: list(items) for k, items in combined.items()}
                context = f"本段 {sid}。已见原片实体：{known}。只客观记录原片内容与前后状态，不编造改编方案。"
                try:
                    result = analyze_frames(source, seg["start"], seg["duration"], directory, intervals, schema, context, dispatch)
                except (Rejected, ValidationError, ValueError) as exc:
                    errors.append(f"{sid}：{str(exc)[:240]}")
                    if progress:
                        progress.segment(sid, "failed", error=str(exc)[:240])
                    continue
                write_atomic(cached, canonical(result))
            evidence = result.get("source", "segment-mp4")
            theme = theme or result["storyTheme"]
            summaries[sid] = result["brief"]
            sounds, lines = [], []
            for interval, item in zip(intervals, result["beats"]):
                action = item["action"].strip().removeprefix(interval["tag"]).strip()
                lines.append(f"{interval['tag']} {action}")
                if state["video"]["hasAudio"] and evidence == "segment-mp4":
                    sounds.append(f"{interval['tag']} {item['sound']} {item['dialogue']}".strip())
            observations[sid] = dict(source=evidence, bounds=[seg["start"],seg["end"]], intervals=intervals, lines=lines,
                                     soundscape="\n".join(sounds) if sounds else "原片无音轨。",
                                     brief=result["brief"])
            if evidence == "all-frames":
                observations[sid].update({k: result[k] for k in ("frameCount", "sheetCount", "batchCount", "batchUsage")})
                if state["video"]["hasAudio"]:
                    observations[sid]["soundscape"] = "原片有音轨，本次仅观察画面，未分析声音或对白。"
            segment_entities[sid] = {
                kind: [dict(item) for item in result.get(kind, [])]
                for kind in ("characters", "scenes", "props")
            }
            for kind, entities in combined.items():
                for item in result[kind]:
                    key = item["origName"].strip().casefold()
                    if key:
                        record = entities.setdefault(key, dict(item, segments=[], representativeSegment=sid))
                        if sid not in record["segments"]:
                            record["segments"].append(sid)
            if progress:
                progress.segment(sid, "done", saved_at=cached.stat().st_mtime, reused=reused)
        if errors:
            raise Rejected(f"{len(observations)}/{len(clips)} 段分析完成。未完成分段：" + "；".join(errors))
        state["backgroundDescriptions"] = observations
        return dict(storyTheme=theme, segmentBriefs=summaries, segmentEntities=segment_entities,
                    **{k: list(v.values()) for k,v in combined.items()})

    def _dir(self, session_id: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{4,64}", session_id):
            raise Rejected("无效的拉片任务编号")
        return self.root / session_id

    def _state_path(self, session_id: str) -> Path:
        return self._dir(session_id) / "state.json"

    def load(self, session_id: str) -> dict[str, Any]:
        p = self._state_path(session_id)
        if not p.is_file():
            raise Rejected("未找到该拉片任务")
        state = json.loads(p.read_text(encoding="utf-8"))
        state["models"] = self._effective_models(state.get("models", {}))
        # Auto-normalize legacy non-sequential '段 XX' labels (e.g. from pre-fix merges) to clean 01..N order
        for idx, seg in enumerate(state.get("segments") or [], 1):
            seg["order"] = idx
            raw_lbl = str(seg.get("label") or "").strip()
            if not raw_lbl or re.fullmatch(r"段\s*\d+", raw_lbl):
                seg["label"] = f"段 {idx:02d}"
        remake_catalog.normalize_title(state)
        # Populate available historical video versions on disk for every segment (so director can preview & pick any R01/R02/...)
        vdir = self._dir(session_id) / "generated_videos"
        if vdir.is_dir():
            vids = state.setdefault("videos", {})
            for seg in state.get("segments") or []:
                sid = seg["id"]
                video = vids.get(sid)
                if video and video.get("status") == "error":
                    version = int(video.get("version") or 1)
                    receipt = remake_compare.run_dir(self, session_id, sid, version) / "trial.json"
                    video["retryToken"] = retry_token(receipt, version, video["status"])
                    if video.get("taskId"):
                        saved = remake_compare.read(receipt) if receipt.is_file() else {}
                        video["canResubmitVideo"] = bool(saved.get("cloudFailed") and saved.get("taskId") == video["taskId"])
                found_versions = []
                for mp4 in sorted(vdir.glob(f"{sid}_R*.mp4")):
                    m = re.fullmatch(rf"{re.escape(sid)}_R(\d+)\.mp4", mp4.name)
                    if not m:
                        continue
                    vno = int(m.group(1))
                    folder = remake_compare.run_dir(self, session_id, sid, vno)
                    found_versions.append({
                        "comparison": remake_compare.version_report(folder, vno),
                        "version": vno,
                        "versionLabel": f"R{vno:02d}",
                        "videoPath": str(mp4),
                        "createdAt": round(mp4.stat().st_mtime, 1),
                    })
                if found_versions:
                    found_versions.sort(key=lambda x: x["version"])
                    cur = vids.setdefault(sid, {
                        "segmentId": sid,
                        "status": "done",
                        "statusText": "已完成",
                        "version": found_versions[-1]["version"],
                        "versionLabel": found_versions[-1]["versionLabel"],
                        "videoPath": found_versions[-1]["videoPath"],
                        "duration": seg.get("duration", 10.0),
                    })
                    cur["versions"] = found_versions
                    # Keep selectedVersion synced with videoPath (or latest finished version if none selected yet)
                    if not cur.get("selectedVersion"):
                        matched = next((fv["version"] for fv in found_versions if fv["videoPath"] == cur.get("videoPath")), None)
                        cur["selectedVersion"] = matched or found_versions[-1]["version"]
        return state

    def save(self, state: dict[str, Any]) -> dict[str, Any]:
        state["updatedAt"] = _now()
        # Retry controls describe a live receipt and must not become part of other saved edits.
        stored = state
        if any("retryToken" in v for v in (state.get("videos") or {}).values() if isinstance(v, dict)):
            stored = dict(state, videos={
                sid: {k: x for k, x in v.items() if k not in ("canResubmitVideo", "retryToken")}
                if isinstance(v, dict) else v for sid, v in state["videos"].items()
            })
        write_atomic(self._state_path(state["id"]), canonical(stored))
        return state

    def details(self, session_id):
        state = self.load(session_id)
        progress = remake_progress.read(self._dir(session_id), state, legacy=True)
        if progress:
            state["analysisProgress"] = progress
        return state

    @staticmethod
    def _session_running_info(st: dict[str, Any]) -> tuple[bool, str]:
        active_video_states = {"queued", "uploading", "submitting", "generating", "retrying"}
        videos = st.get("videos") or {}
        if isinstance(videos, dict):
            active_videos = sum(
                1 for v in videos.values()
                if isinstance(v, dict) and v.get("status") in active_video_states
            )
            if active_videos > 0:
                total = len(st.get("segments") or [])
                return True, f"视频生成 {active_videos}/{total}" if total else "视频生成中"
        bgm = st.get("bgm") or {}
        if isinstance(bgm, dict) and bgm.get("status") in {"queued", "submitting", "generating", "retrying"}:
            return True, "配乐生成中"
        assets = st.get("assets") or []
        if any(isinstance(a, dict) and a.get("status") in {"queued", "generating", "running"} for a in assets):
            return True, "素材生图中"
        return False, ""

    def list_sessions(self, project_id: str | None = None) -> list[dict[str, Any]]:
        return remake_catalog.cards(self, project_id)

    @staticmethod
    def _target_aspect(state: dict[str, Any]) -> str:
        valid = ("9:16", "16:9", "3:4", "4:3", "1:1", "2:3", "3:2", "21:9")
        models = state.get("models") or {}
        for cand in (models.get("targetAspect"), models.get("imageAspect"), (state.get("video") or {}).get("aspect")):
            if cand in valid:
                return str(cand)
        return "9:16"

    # ---------- Entry: Create session from uploaded video ----------
    def create_session(
        self,
        *,
        video_bytes_path: Path,
        original_filename: str,
        project_id: str,
        project_name: str,
        title: str | None = None,
        initial_instructions: str = "",
        models: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        models = dict(models or {})
        if self.wb and hasattr(self.wb, "system_image_channel"):
            if not models.get("imageProvider"):
                defaults = self.wb.system_image_channel()
                models["imageProvider"] = defaults["provider"]
            channel = models["imageProvider"]
            if channel in self.wb.image_providers_map and not models.get("imageModel"):
                models["imageModel"] = self.wb._image_capabilities(channel).get("defaultModel")
        models = self._effective_models(models)
        if self.wb:
            for role in ("vision", "writing"):
                self._resolve_role({"models": models}, role)
        sid = "rmk_" + uuid.uuid4().hex[:10]
        sdir = self._dir(sid)
        sdir.mkdir(parents=True, exist_ok=True)
        src_path = sdir / "source.mp4"
        shutil.copy2(video_bytes_path, src_path)
        meta = probe_video(src_path)
        meta["sha256"] = _sha256_file(src_path)
        meta["filename"] = original_filename
        meta["path"] = str(src_path)

        cut_info = detect_cuts_and_waveform(
            src_path,
            duration=meta["duration"],
            has_audio=meta["hasAudio"],
            threshold=DEFAULT_SCENE_THRESHOLD,
        )

        from datetime import datetime
        date_tag = datetime.now().strftime("%m%d")
        state: dict[str, Any] = {
            "id": sid,
            "mode": "remake",
            "projectId": project_id,
            "projectName": project_name or "PUGGY ROOM",
            "initialInstructions": initial_instructions.strip(),
            "models": {
                "visionModel": (models or {}).get("visionModel") or "gemini-video",
                "promptModel": (models or {}).get("promptModel") or "default-writer",
                "visionEffort": models.get("visionEffort", ""),
                "writingEffort": models.get("writingEffort", ""),
                "imageModel": (models or {}).get("imageModel") or "",
                "imageProvider": (models or {}).get("imageProvider") or "openai-images",
                "targetAspect": (models or {}).get("targetAspect") or (models or {}).get("imageAspect") or meta["aspect"],
                "imageAspect": (models or {}).get("targetAspect") or (models or {}).get("imageAspect") or meta["aspect"],
                "videoChannel": (models or {}).get("videoChannel") or "h3-ref2va",
            },
            "step": 1,
            "video": meta,
            "cutAnalysis": {
                "threshold": cut_info["threshold"],
                "sceneCuts": cut_info["sceneCuts"],
                "silencePoints": cut_info["silencePoints"],
                "waveform": cut_info["waveform"],
            },
            "segments": cut_info["segments"],
            "backgroundDescriptions": {},
            "assets": [],
            "prompts": {},
            "videos": {},
            "finecut": {
                "captionStyle": "brand",
                "captions": [],
                "includeBrandOutro": "puggy" in (project_name or "").lower(),
                "bgmGainDb": -14,
                "outputVideo": None,
            },
            "publishCopy": None,
            "createdAt": _now(),
            "updatedAt": _now(),
        }
        if project_id and hasattr(self.wb,"_current_baseline"):
            from .db import connect
            with connect(self.wb.db_path) as db:
                if db.execute("SELECT 1 FROM project WHERE id=?",(project_id,)).fetchone():
                    source,_ = self.wb._current_baseline(db,project_id,"characterStandard")
                    state["roleSnapshot"] = self.wb.store.put_blob(source[1]) if source else ""
        # Reserve the number and publish the new state together, including archived sessions.
        with remake_catalog.catalog_lock(self):
            code = remake_catalog.next_code(self, project_id)
            state["code"] = code
            state["title"] = (title or "").strip() or f"{code} · 拉片 {date_tag}"
            if getattr(self.wb, "db_path", None):
                from .db import transaction
                from .spworks import identity
                with transaction(self.wb.db_path) as db:
                    uid = identity(db, project_id, "remake:" + sid)
                    if uid:
                        state["publishingWork"] = uid
                        return self.save(state)
            return self.save(state)

    # ---------- Step 1: Update cuts manually or re-detect with new threshold ----------
    @contextmanager
    def _cut_lock(self, session_id):
        if not self._state_path(session_id).is_file():
            raise Rejected("未找到该拉片任务")
        with (self._dir(session_id) / "analysis.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Rejected("本集正在处理分段，请等待当前操作完成")
            yield

    def update_segments(self, session_id: str, segments: list[dict[str, Any]]) -> dict[str, Any]:
        with self._cut_lock(session_id):
            return self._update_segments(session_id, segments)

    def _update_segments(self, session_id, segments):
        state = self.load(session_id)
        if not segments:
            raise Rejected("至少需要保留 1 个视频片段")
        dur = state["video"]["duration"]
        cleaned = []
        for idx, seg in enumerate(sorted(segments, key=lambda x: float(x["start"]))):
            s0 = max(0.0, round(float(seg["start"]), 3))
            s1 = min(dur, round(float(seg["end"]), 3))
            if s1 - s0 < 0.5:
                raise Rejected(f"第 {idx + 1} 段时长过短（须 ≥ 0.5 秒）")
            raw_label = str(seg.get("label") or "").strip()
            label = f"段 {idx + 1:02d}" if (not raw_label or re.fullmatch(r"段\s*\d+", raw_label)) else raw_label
            cleaned.append({
                "id": f"S{idx + 1:02d}",
                "order": idx + 1,
                "start": s0,
                "end": s1,
                "duration": round(s1 - s0, 3),
                "cutSource": seg.get("cutSource", "manual"),
                "label": label,
            })
        state["segments"] = cleaned
        return self.save(state)

    def redetect_segments(self, session_id: str, threshold: float) -> dict[str, Any]:
        with self._cut_lock(session_id):
            return self._redetect_segments(session_id, threshold)

    def _redetect_segments(self, session_id, threshold):
        state = self.load(session_id)
        src_path = Path(state["video"]["path"])
        cut_info = detect_cuts_and_waveform(
            src_path,
            duration=state["video"]["duration"],
            has_audio=state["video"]["hasAudio"],
            threshold=max(0.03, min(0.8, float(threshold))),
        )
        state["cutAnalysis"].update({
            "threshold": cut_info["threshold"],
            "sceneCuts": cut_info["sceneCuts"],
            "silencePoints": cut_info["silencePoints"],
            "waveform": cut_info["waveform"],
        })
        state["segments"] = cut_info["segments"]
        return self.save(state)

    # Step 1 -> Step 2: analyze the original cuts and bind the resulting assets.
    def confirm_segments_and_prepare_assets(self, session_id: str, cancel_pending=False) -> dict[str, Any]:
        with self._cut_lock(session_id):
            state = self.load(session_id)
            complete = state.get("backgroundDescriptions", {})
            already_ready = state.get("step", 1) > 1 and all(
                    complete.get(seg["id"], {}).get("source") in ("segment-mp4", "all-frames")
                    and complete[seg["id"]].get("bounds") == [seg["start"],seg["end"]] for seg in state["segments"])
            with (nullcontext() if already_ready else remake_progress.AnalysisProgress.track(self._dir(session_id), state)) as progress:
                if cancel_pending:
                    from .remake_dispatch import cancel_pending as cancel, reading_connection
                    if progress:
                        progress.record("正在核对并停止上一次分析请求")
                    reader = reading_connection(*self._resolve_vision_executor(state))
                    cancel(self, session_id, reader)
                if already_ready:
                    remake_language.localize_saved(self, state)
                else:
                    self._prepare_segment_assets(state, progress)
            return self.details(session_id)

    def _prepare_segment_assets(self, state, progress):
        session_id = state["id"]
        clips_dir = self._dir(session_id) / "clips"
        clips_dir.mkdir(exist_ok=True)
        src_path = Path(state["video"]["path"])
        clips = []
        revision = src_path.stat().st_mtime_ns
        for index, seg in enumerate(state["segments"], 1):
            clip_out = clips_dir / (remake_progress.clip_stem(seg, revision) + ".mp4")
            if not clip_out.is_file():
                progress.record(f"正在准备第 {index}/{len(state['segments'])} 段原片")
                pending = clip_out.with_suffix(".partial.mp4")
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(seg["start"]), "-t", str(seg["duration"]),
                    "-i", str(src_path), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags",
                    "+faststart", str(pending)], check=True)
                pending.replace(clip_out)
            seg["clipPath"] = str(clip_out)
            clips.append((seg["id"], clip_out))

        seg_ids = [s["id"] for s in state["segments"]]
        hints = _parse_initial_instructions(state.get("initialInstructions", ""), seg_ids)
        library = self.list_project_library(state.get("projectId", ""))
        is_puggy = "puggy" in (state.get("projectName") or "").lower()

        def clip_url_for(seg_id: str | None) -> str:
            sid = seg_id if seg_id in seg_ids else (seg_ids[0] if seg_ids else "S01")
            return f"/api/remake/sessions/{session_id}/media/source-clip?segmentId={sid}"

        # Call user's selected vision model to recognize real characters, scenes & props from segment MP4s
        progress.record("正在识别分段画面", phase="recognizing")
        recognized = self._recognize_with_model(state, clips, progress)
        if state.get("step", 1) > 1:
            return self._save_analysis(state)
        progress.record(f"{len(clips)}/{len(clips)} 段已识别 · 正在整理全片观察", phase="planning")
        if recognized and str(recognized.get("storyTheme") or "").strip():
            theme = str(recognized["storyTheme"]).strip()
            code = state.get("code") or "R01"
            state["code"] = code
            # Upgrade default date placeholder title to rule-based 'R01 · 剧情主题'
            if re.match(r"^R\d+\s*·\s*拉片", str(state.get("title") or "")) or str(state.get("title") or "").startswith("拉片 · "):
                theme = remake_language.translate(self, state, [theme]).get(theme, theme)
                state["title"] = f"{code} · {theme[:20]}"

        from . import remake_plan
        planned_entities = recognized
        if remake_plan.needs_plan(recognized):
            progress.record(f"{len(clips)}/{len(clips)} 段已识别 · 正在制定整集改编方案")
            envelope = remake_plan.plan_adaptation(self, state, recognized)
            plan = envelope["plan"]
            state["adaptationPlan"] = {
                "basisHash": envelope["basisHash"],
                "overallConcept": plan.get("overallConcept", ""),
                "segmentPlans": plan.get("segmentPlans", {}),
            }
            planned_entities = dict(
                recognized,
                characters=plan["characters"],
                scenes=plan["scenes"],
                props=plan["props"],
            )

        progress.record(f"{len(clips)}/{len(clips)} 段已识别 · 正在绑定素材并准备素材卡", phase="binding")
        assets: list[dict[str, Any]] = []

        if planned_entities and (planned_entities.get("characters") or planned_entities.get("scenes") or planned_entities.get("props")):
            for idx, ch in enumerate(planned_entities.get("characters") or [], 1):
                orig = str(ch.get("origName") or f"原片角色 {idx}").strip()
                rep_seg = ch.get("representativeSegment") or (ch.get("segments") or seg_ids)[0]
                ch_segs = [s for s in (ch.get("segments") or seg_ids) if s in seg_ids] or seg_ids
                sug = str(ch.get("suggestedReplaceName") or "").strip()
                if not sug and is_puggy:
                    if any(k in orig for k in ("橘", "橙", "orange", "金渐层")):
                        sug = "MILO"
                    elif any(k in orig for k in ("白", "花", "white", "tabby", "蓝")):
                        sug = "LEO"
                lib_hit = self._match_library_image(library, [sug], category="character") if sug else None
                role_meta = next((r for r in PUGGY_FIXED_ROLES if r["name"].lower() == sug.lower()), None) if sug else None
                assets.append({
                    "id": f"asset_char_{idx}",
                    "category": "character",
                    "title": f"{orig} → {sug}" if sug else f"{orig}（未绑定）",
                    "origName": orig,
                    "origClipUrl": clip_url_for(rep_seg),
                    "actionMode": "replace" if sug else "keep",
                    "boundAssetName": lib_hit["name"] if lib_hit else sug,
                    "boundAssetNote": role_meta["subtitle"] if role_meta else (lib_hit["usage"] if lib_hit else "未绑定则按原样描述"),
                    "boundImageUrl": lib_hit["imageUrl"] if lib_hit else "",
                    "boundLibraryId": lib_hit["id"] if lib_hit else "",
                    "promptDesc": role_meta["promptDesc"] if role_meta else str(ch.get("imagePromptEn") or ch.get("visualDesc") or orig),
                    "noHumanSpeech": bool(role_meta and role_meta.get("noHumanSpeech")),
                    "segments": ch_segs,
                    "isAddedRole": False,
                    "addedActionBySegment": {},
                })
            for idx, sc in enumerate(planned_entities.get("scenes") or [], 1):
                orig = str(sc.get("origName") or f"原片场景 {idx}").strip()
                sug = str(sc.get("suggestedReplaceName") or "").strip()
                diff = str(sc.get("diffDesign") or "").strip()
                rep_seg = sc.get("representativeSegment") or (sc.get("segments") or seg_ids)[0]
                sc_segs = [s for s in (sc.get("segments") or seg_ids) if s in seg_ids] or seg_ids
                lib_hit = self._match_target_library(
                    library, orig=orig, target=sug, category="scene",
                    extra_hints=[hints.get("sceneNote", "")],
                )
                target_name = lib_hit["name"] if lib_hit else (sug if sug and sug != orig else "")
                assets.append({
                    "id": f"asset_scene_{idx}",
                    "category": "scene",
                    "title": f"{orig} → {target_name}" if target_name else f"场景 · {orig}",
                    "origName": orig,
                    "origClipUrl": clip_url_for(rep_seg),
                    "actionMode": "replace" if lib_hit else ("generate" if target_name else "keep"),
                    "boundAssetName": target_name,
                    "boundAssetNote": "项目资产库自动复用" if lib_hit else (f"差异化方案：{diff}" if diff else "可从项目资产库选图或点击生成单图"),
                    "boundImageUrl": lib_hit["imageUrl"] if lib_hit else "",
                    "boundLibraryId": lib_hit["id"] if lib_hit else "",
                    "promptDesc": str(sc.get("imagePromptEn") or sc.get("visualDesc") or orig),
                    "segments": sc_segs,
                    "isAddedRole": False,
                })
            for idx, pr in enumerate(planned_entities.get("props") or [], 1):
                orig = str(pr.get("origName") or f"原片道具 {idx}").strip()
                state_label = str(pr.get("stateLabel") or "").strip()
                diff = str(pr.get("diffDesign") or f"差异化定制 {orig}").strip()
                rep_seg = pr.get("representativeSegment") or (pr.get("segments") or seg_ids)[0]
                pr_segs = [s for s in (pr.get("segments") or seg_ids) if s in seg_ids] or seg_ids
                sug = str(pr.get("suggestedReplaceName") or "").strip()
                lib_hit = self._match_target_library(
                    library, orig=orig, target=sug, category="prop", state_label=state_label,
                )
                target_name = lib_hit["name"] if lib_hit else (sug or orig)
                orig_label = f"{orig}（{state_label}）" if state_label else orig
                title = f"{orig_label} → {target_name}" if target_name != orig else f"道具 · {orig_label}"
                card = {
                    "id": f"asset_prop_{idx}",
                    "category": "prop",
                    "title": title,
                    "origName": orig,
                    "origClipUrl": clip_url_for(rep_seg),
                    "actionMode": "replace" if lib_hit else "generate",
                    "boundAssetName": target_name,
                    "boundAssetNote": "项目资产库复用" if lib_hit else f"差异化方案：{diff}",
                    "boundImageUrl": lib_hit["imageUrl"] if lib_hit else "",
                    "boundLibraryId": lib_hit["id"] if lib_hit else "",
                    "promptDesc": pr.get("imagePromptEn") or f"{diff} ({pr.get('visualDesc') or orig})",
                    "segments": pr_segs,
                    "isAddedRole": False,
                }
                if state_label:
                    card["stateLabel"] = state_label
                assets.append(card)
        if hints["addOwner"]:
            target_segs = hints["ownerSegments"] or seg_ids[:1]
            owner_lib = self._match_library_image(library, ["女主人", "主人", "owner"], category="character")
            assets.append({
                "id": "asset_added_owner",
                "category": "added_role",
                "title": "补入角色 · 女主人",
                "origName": "原片无此角色",
                "origFrameUrl": "",
                "actionMode": "replace",
                "boundAssetName": owner_lib["name"] if owner_lib else "女主人",
                "boundAssetNote": "PUGGY ROOM 固定角色库补入",
                "boundImageUrl": owner_lib["imageUrl"] if owner_lib else "",
                "boundLibraryId": owner_lib["id"] if owner_lib else "",
                "promptDesc": PUGGY_FIXED_ROLES[2]["promptDesc"],
                "segments": target_segs,
                "isAddedRole": True,
                "addedActionBySegment": {s: hints["ownerAction"] for s in target_segs},
            })

        state["assets"] = assets
        remake_language.localize_display(self,state)
        state["visionRecognized"] = bool(recognized)
        state["step"] = max(state.get("step", 2), 2)
        return self._save_analysis(state)

    def _save_analysis(self, state):
        # A director can save model settings while a long-running analysis is observing its frozen inputs.
        with self._get_state_lock():
            state["models"] = self.load(state["id"])["models"]
            return self.save(state)

    def _load_saved_observations(self, state: dict[str, Any]) -> dict[str, Any]:
        """Reconstruct full-episode recognized entities from saved per-segment analysis.json without vision calls."""
        vdir = self._dir(state["id"]) / "vision_run"
        combined = {key: {} for key in ("characters", "scenes", "props")}
        segment_entities: dict[str, dict[str, list[dict[str, Any]]]] = {}
        summaries: dict[str, str] = {}
        theme = ""
        missing: list[str] = []
        for seg in state.get("segments") or []:
            sid = seg["id"]
            clip_path = Path(seg.get("clipPath") or "")
            candidate = vdir / clip_path.stem / "analysis.json" if clip_path.stem else None
            if not (candidate and candidate.is_file()):
                prefix = f"{sid}-{round(float(seg['start']) * 1000)}-{round(float(seg['end']) * 1000)}-"
                matches = sorted(vdir.glob(f"{prefix}*/analysis.json")) if vdir.is_dir() else []
                candidate = matches[-1] if matches else None
            if not (candidate and candidate.is_file()):
                missing.append(sid)
                continue
            result = json.loads(candidate.read_bytes())
            theme = theme or str(result.get("storyTheme") or "")
            summaries[sid] = str(result.get("brief") or "")
            segment_entities[sid] = {
                kind: [dict(item) for item in result.get(kind, [])]
                for kind in ("characters", "scenes", "props")
            }
            for kind, entities in combined.items():
                for item in result.get(kind, []):
                    key = str(item.get("origName") or "").strip().casefold()
                    if key:
                        record = entities.setdefault(key, dict(item, segments=[], representativeSegment=sid))
                        if sid not in record["segments"]:
                            record["segments"].append(sid)
        if missing:
            raise Rejected(f"缺少以下分段已保存的原片画面观察：{'、'.join(missing)}，请先完成第 1 步全帧分析")
        return dict(
            storyTheme=theme,
            segmentBriefs=summaries,
            segmentEntities=segment_entities,
            **{k: list(v.values()) for k, v in combined.items()},
        )

    def reconcile_adaptation_plan(
        self,
        session_id: str,
        *,
        apply: bool = False,
        initial_instructions: str | None = None,
    ) -> dict[str, Any]:
        """Run unified adaptation planning directly on an existing Step 2+ card wall, reusing saved observations."""
        from . import remake_plan

        state = self.load(session_id)
        if state.get("step", 1) < 2:
            raise Rejected("当前仍在第 1 步，请先确认分段并完成原片分析")
        working = json.loads(json.dumps(state))
        if initial_instructions is not None:
            working["initialInstructions"] = initial_instructions.strip()

        recognized = self._load_saved_observations(working)
        envelope = remake_plan.plan_adaptation(self, working, recognized)
        plan = envelope["plan"]

        seg_ids = [s["id"] for s in working.get("segments") or []]
        library = self.list_project_library(working.get("projectId", ""))
        is_puggy = "puggy" in (working.get("projectName") or "").lower()
        existing_assets = list(working.get("assets") or [])
        used_existing_ids: set[str] = set()

        def clip_url_for(seg_id: str | None) -> str:
            sid = seg_id if seg_id in seg_ids else (seg_ids[0] if seg_ids else "S01")
            return f"/api/remake/sessions/{session_id}/media/source-clip?segmentId={sid}"

        def find_existing(category: str, orig: str, state_label: str) -> dict[str, Any] | None:
            o_key = orig.strip().casefold()
            s_key = state_label.strip().casefold()
            for a in existing_assets:
                if a["id"] in used_existing_ids or a.get("isAddedRole") or a.get("category") != category:
                    continue
                if str(a.get("origName") or "").strip().casefold() == o_key and str(a.get("stateLabel") or "").strip().casefold() == s_key:
                    return a
            for a in existing_assets:
                if a["id"] in used_existing_ids or a.get("isAddedRole") or a.get("category") != category:
                    continue
                if str(a.get("origName") or "").strip().casefold() == o_key and not str(a.get("stateLabel") or "").strip():
                    return a
            return None

        next_prop_num = max(
            [int(m.group(1)) for a in existing_assets if (m := re.fullmatch(r"asset_prop_(\d+)", str(a.get("id") or "")))]
            or [0]
        ) + 1
        next_scene_num = max(
            [int(m.group(1)) for a in existing_assets if (m := re.fullmatch(r"asset_scene_(\d+)", str(a.get("id") or "")))]
            or [0]
        ) + 1
        next_char_num = max(
            [int(m.group(1)) for a in existing_assets if (m := re.fullmatch(r"asset_char_(\d+)", str(a.get("id") or "")))]
            or [0]
        ) + 1

        reconciled_assets: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        summary = {"reuse": 0, "replaceImage": 0, "addState": 0}

        for kind, category in (("characters", "character"), ("scenes", "scene"), ("props", "prop")):
            for entry in plan.get(kind) or []:
                orig = str(entry.get("origName") or "").strip()
                state_label = str(entry.get("stateLabel") or "").strip() if category == "prop" else ""
                sug = str(entry.get("suggestedReplaceName") or "").strip()
                if category == "character" and not sug and is_puggy:
                    if any(k in orig for k in ("橘", "橙", "orange", "金渐层")):
                        sug = "MILO"
                    elif any(k in orig for k in ("白", "花", "white", "tabby", "蓝")):
                        sug = "LEO"
                diff = str(entry.get("diffDesign") or f"差异化定制 {orig}").strip()
                segs = [s for s in (entry.get("segments") or seg_ids) if s in seg_ids] or seg_ids[:1]
                rep_seg = entry.get("representativeSegment") or segs[0]
                target_name = sug or (orig if category == "prop" else "")
                orig_label = f"{orig}（{state_label}）" if state_label else orig

                old = find_existing(category, orig, state_label)
                if old is not None:
                    used_existing_ids.add(old["id"])
                    old_target = str(old.get("boundAssetName") or "").strip()
                    has_img = bool(old.get("boundImageUrl"))
                    director_kept_or_removed = old.get("actionMode") in ("keep", "remove")
                    director_lib_bound = bool(old.get("boundLibraryId"))
                    same_target = (
                        not target_name
                        or old_target.casefold() == target_name.casefold()
                        or (category == "character" and old_target.casefold() == sug.casefold())
                    )
                    if director_kept_or_removed or director_lib_bound or (has_img and same_target):
                        updated = dict(old)
                        updated["segments"] = segs
                        if state_label:
                            updated["stateLabel"] = state_label
                        if not director_kept_or_removed and old_target and old_target != orig and category in ("prop", "scene"):
                            updated["title"] = f"{orig_label} → {old_target}"
                        reconciled_assets.append(updated)
                        summary["reuse"] += 1
                        items.append({
                            "action": "reuse",
                            "category": category,
                            "assetId": old["id"],
                            "origName": orig,
                            "stateLabel": state_label,
                            "previousTarget": old_target,
                            "plannedTarget": target_name or old_target,
                            "segments": segs,
                            "reason": "保留导演设置或已匹配现有成图",
                        })
                        continue

                    lib_hit = self._match_target_library(
                        library, orig=orig, target=target_name, category=category, state_label=state_label
                    ) if target_name else None
                    final_target = lib_hit["name"] if lib_hit else (target_name or orig)
                    title = (
                        f"{orig_label} → {final_target}"
                        if final_target and final_target != orig
                        else (f"道具 · {orig_label}" if category == "prop" else f"场景 · {orig}")
                    )
                    updated = dict(old)
                    updated.update({
                        "title": title,
                        "actionMode": "replace" if lib_hit else ("generate" if category == "prop" or final_target else "keep"),
                        "boundAssetName": final_target,
                        "boundAssetNote": "项目资产库复用" if lib_hit else f"差异化方案：{diff}",
                        "boundImageUrl": lib_hit["imageUrl"] if lib_hit else "",
                        "boundImagePath": "",
                        "boundLibraryId": lib_hit["id"] if lib_hit else "",
                        "promptDesc": entry.get("imagePromptEn") or f"{diff} ({entry.get('visualDesc') or orig})",
                        "segments": segs,
                    })
                    if state_label:
                        updated["stateLabel"] = state_label
                    reconciled_assets.append(updated)
                    summary["replaceImage"] += 1
                    items.append({
                        "action": "replace_image",
                        "category": category,
                        "assetId": old["id"],
                        "origName": orig,
                        "stateLabel": state_label,
                        "previousTarget": old_target,
                        "plannedTarget": final_target,
                        "segments": segs,
                        "reason": "目标道具变更或尚无成图，需按统一方案重绘" if not lib_hit else "目标已命中项目素材库",
                    })
                    continue

                if category == "prop":
                    new_id = f"asset_prop_{next_prop_num}"
                    next_prop_num += 1
                elif category == "scene":
                    new_id = f"asset_scene_{next_scene_num}"
                    next_scene_num += 1
                else:
                    new_id = f"asset_char_{next_char_num}"
                    next_char_num += 1
                lib_hit = self._match_target_library(
                    library, orig=orig, target=target_name, category=category, state_label=state_label
                ) if target_name else None
                final_target = lib_hit["name"] if lib_hit else (target_name or orig)
                title = (
                    f"{orig_label} → {final_target}"
                    if final_target and final_target != orig
                    else (f"道具 · {orig_label}" if category == "prop" else f"场景 · {orig}")
                )
                card = {
                    "id": new_id,
                    "category": category,
                    "title": title,
                    "origName": orig,
                    "origClipUrl": clip_url_for(rep_seg),
                    "actionMode": "replace" if lib_hit else "generate",
                    "boundAssetName": final_target,
                    "boundAssetNote": "项目资产库复用" if lib_hit else f"差异化方案：{diff}",
                    "boundImageUrl": lib_hit["imageUrl"] if lib_hit else "",
                    "boundLibraryId": lib_hit["id"] if lib_hit else "",
                    "promptDesc": entry.get("imagePromptEn") or f"{diff} ({entry.get('visualDesc') or orig})",
                    "segments": segs,
                    "isAddedRole": False,
                }
                if state_label:
                    card["stateLabel"] = state_label
                reconciled_assets.append(card)
                summary["addState"] += 1
                items.append({
                    "action": "add_state",
                    "category": category,
                    "assetId": new_id,
                    "origName": orig,
                    "stateLabel": state_label,
                    "previousTarget": "",
                    "plannedTarget": final_target,
                    "segments": segs,
                    "reason": "新增阶段状态卡并绑定对应分段",
                })

        for old in existing_assets:
            if old["id"] not in used_existing_ids:
                reconciled_assets.append(old)

        report = {
            "sessionId": session_id,
            "applied": bool(apply),
            "basisHash": envelope["basisHash"],
            "overallConcept": plan.get("overallConcept", ""),
            "segmentPlans": plan.get("segmentPlans", {}),
            "summary": summary,
            "items": items,
        }
        if not apply:
            return report

        working["adaptationPlan"] = {
            "basisHash": envelope["basisHash"],
            "overallConcept": plan.get("overallConcept", ""),
            "segmentPlans": plan.get("segmentPlans", {}),
        }
        working["assets"] = reconciled_assets
        remake_language.localize_display(self, working)
        saved = self.save(working)
        report["state"] = saved
        return report

    def _build_asset_image_prompt(self, target: dict[str, Any], custom_prompt: str = "") -> str:
        if custom_prompt.strip():
            return custom_prompt.strip()
        desc = target.get("promptDesc") or target.get("title") or target.get("origName") or "object"
        cat = target.get("category")
        if cat == "prop":
            return (
                "Single isolated physical object product photography on a pure solid white blank background, "
                "centered full-view studio shot, soft even studio lighting, clean crisp edges, realistic texture, "
                "no hands, no characters, no other objects, no scene clutter, no text, no watermark. "
                f"Object: {desc}. Keep the same functional type as the original prop, with clearly distinct color, material, and silhouette."
            )
        if cat == "scene":
            return (
                "Clean empty environment background photograph, natural lighting, realistic cinematic depth, "
                "no people, no cats, no animals, no text, no watermark. "
                f"Scene: {desc}."
            )
        return (
            "Clean studio single character reference portrait on a neutral blank background, "
            "no text, no watermark. "
            f"Character: {desc}."
        )

    def _run_single_asset_image(self, session_id: str, state_snapshot: dict[str, Any], target: dict[str, Any], custom_prompt: str = "") -> tuple[str, str] | None:
        if not self.wb or not getattr(self.wb, "image_providers_map", None):
            raise Rejected("当前工作台未配置可用的图像通道")
        provider_key = state_snapshot["models"].get("imageProvider")
        provider = self.wb.image_providers_map.get(provider_key)
        if not provider:
            raise Rejected("所选生图通道不可用：" + str(provider_key))
        standards = self._standards(state_snapshot)
        from .roleassembly import paired, image_text, exact
        name = (target.get("boundAssetName") or target.get("title") or "").strip().casefold()
        found = next(((k,r) for k,r in standards.get("roles",{}).items() if name in
                     {s.casefold() for s in [k,r.get("name"),*r.get("aliases",[])] if s}),None)
        portrait = []
        if paired(standards) and found and target.get("category") in ("character","added_role"):
            key,record = found
            if not record.get("sha256") or not self.wb.store.blob_path(record["sha256"]).is_file():
                raise Rejected(f"{key} 缺少身份参考原图")
            portrait = [str(self.wb.store.blob_path(record["sha256"]))]
            variable = custom_prompt.strip() or "Single character portrait on a neutral studio background."
            variable = remake_language.translate(self,state_snapshot,[variable],english=True).get(variable,variable)
            prompt = image_text(variable,[dict(en=exact(record,key,"en"))],english=True)
        else:
            prompt = self._build_asset_image_prompt(target, custom_prompt)
            prompt = remake_language.translate(self,state_snapshot,[prompt],english=True).get(prompt,prompt)
        req_id = f"rmk_{session_id}_{target['id']}_{int(time.time() * 1000)}"
        caps = self.wb._image_capabilities(provider_key)
        avail_sizes = caps.get("sizes") or []
        target_aspect = self._target_aspect(state_snapshot)
        if target.get("category") != "prop" and provider_key == "gemini-image-api" and target_aspect in ("16:9","9:16"):
            size = "1536x864" if target_aspect == "16:9" else "864x1536"
        elif target.get("category") == "prop" or target_aspect == "1:1":
            size = "1024x1024"
        elif target_aspect in ("16:9", "4:3", "3:2", "21:9"):
            size = "1536x1024"
        else:
            size = "1024x1536"
        if avail_sizes and size not in avail_sizes:
            size = avail_sizes[0]
        avail_models = caps.get("models") or []
        model = state_snapshot["models"].get("imageModel") or caps.get("defaultModel")
        if (model or avail_models or caps.get("requiresModel")) and model not in avail_models:
            raise Rejected("请在拉片设置选择该通道的生图型号")
        req = {
            "local_request_id": req_id,
            "operation": "generate",
            "model": model,
            "prompt": prompt,
            "size": size,
            "quality": "medium",
            "inputs": portrait,
        }
        if provider_key in ("gemini-image-api","openai-image-api"):
            from .remake_images import dispatch
            if provider_key == "gemini-image-api":
                cfg, _ = provider.selected()
                req["connectionBinding"] = cfg["binding"]
            dispatch(self, state_snapshot, target, provider_key, req)
            return None
        outcome = provider.submit(req)
        if outcome.state not in ("succeeded", "done") or not getattr(outcome, "data", None):
            raise Rejected(f"生图失败：{outcome.diagnostic or outcome.state}")
        out_png, url = remake_compare.generated_asset(self,session_id,outcome.data)
        target.pop("generatedCaption",None)
        # This English fragment is reused in generation prompts for the same image.
        try:
            visual_caption = self._caption_generated_asset(state_snapshot, target, out_png)
        except Rejected as exc:
            target["captionError"] = str(exc)
            visual_caption = ""

        if visual_caption:
            target["generatedCaption"] = visual_caption
        return str(out_png), url

    def _caption_generated_asset(self, state: dict[str, Any], target: dict[str, Any], image_path: Path) -> str:
        executor, model_name = self._resolve_vision_executor(state)
        if executor is None or not image_path.is_file():
            return ""
        from .executors.base import ExecRequest
        workdir = self._dir(state["id"]) / "asset_descriptions" / target["id"]
        workdir.mkdir(parents=True, exist_ok=True)
        schema = {
            "type": "object",
            "properties": {"caption": {"type": "string"}},
            "required": ["caption"],
            "additionalProperties": False,
        }
        try:
            outcome = self._model_call(state, "vision", executor, ExecRequest(
                run_id=f"rmk_cap_{target['id']}_{uuid.uuid4().hex[:6]}",
                purpose="create",
                kind="draft",
                prompt=(
                    "Describe the EXACT single physical object/scene shown in this reference image in ONE concise, concrete English phrase "
                    "(exact color, material, shape, and notable surface details; 12–28 English words; NO 'or' alternatives, NO Chinese, NO mention of white background)."
                ),
                schema=schema,
                session_mode="ephemeral",
                workdir=workdir,
                model=model_name,
                timeout=60,
                images=[str(image_path)],
            ))
            if outcome.ok and isinstance(outcome.structured, dict):
                caption = str(outcome.structured.get("caption") or "").strip()
                if caption:
                    return caption
            raise Rejected(outcome.diagnostic or "视觉型号未返回有效图片描述")
        except Rejected:
            raise
        except Exception as exc:
            raise Rejected(f"图片描述失败：{exc}") from exc

    def caption_asset(self, session_id, asset_id):
        state = self.load(session_id)
        target = next((a for a in state["assets"] if a["id"] == asset_id), None)
        if not target or not target.get("boundImagePath"):
            raise Rejected("该卡片没有已生成图片")
        error = ""
        try:
            caption = self._caption_generated_asset(state, target, Path(target["boundImagePath"]))
        except Rejected as exc:
            caption, error = "", str(exc)
        with self._get_state_lock():
            latest = self.load(session_id)
            item = next((a for a in latest["assets"] if a["id"] == asset_id), None)
            if item and item.get("boundImageUrl") == target.get("boundImageUrl"):
                item["captionPending"] = not bool(caption)
                item["captionError"] = error
                if caption:
                    item["promptDesc"] = caption
                self.save(latest)
        return latest

    def generate_asset_image(self, session_id: str, asset_id: str, custom_prompt: str = "") -> dict[str, Any]:
        """Generate a real single image for a prop/scene/character card using the selected image provider."""
        state = self.load(session_id)
        target = next((a for a in state["assets"] if a["id"] == asset_id), None)
        if not target:
            raise Rejected("未找到该素材卡片")
        result = self._run_single_asset_image(session_id, state, target, custom_prompt)
        if result is None:
            return self.load(session_id)
        out_png, url = result
        # Re-load latest state before saving so concurrent single-card requests never overwrite each other
        latest = self.load(session_id)
        t_latest = next((a for a in latest["assets"] if a["id"] == asset_id), None)
        if t_latest:
            t_latest["actionMode"] = "generate"
            remake_compare.remember_image(t_latest,url)
            t_latest["boundImagePath"] = out_png
            t_latest["boundImageUrl"] = url
            t_latest["captionError"] = target.get("captionError","")
            t_latest["captionPending"] = not bool(target.get("generatedCaption"))
            if target.get("generatedCaption"):
                t_latest["promptDesc"] = target["generatedCaption"]
            t_latest["boundAssetNote"] = "已生成纯白底单物体实物图" if t_latest.get("category") == "prop" else "已生成差异化单图"
        return self.save(latest)

    def generate_batch_assets(self, session_id: str, asset_ids: list[str] | None = None) -> dict[str, Any]:
        """Concurrently generate images for all missing prop/scene cards (or specified asset_ids)."""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import threading

        state = self.load(session_id)
        if asset_ids:
            targets = [a for a in state["assets"] if a["id"] in set(asset_ids)]
        else:
            targets = [
                a for a in state["assets"]
                if a.get("actionMode") == "generate" and not a.get("boundImageUrl")
            ]
        if not targets:
            return state

        save_lock = threading.Lock()
        errors: list[str] = []

        def _worker(asset_item: dict[str, Any]):
            result = self._run_single_asset_image(session_id, state, asset_item)
            if result is None:
                return
            out_png, url = result
            with save_lock:
                latest = self.load(session_id)
                t_latest = next((a for a in latest["assets"] if a["id"] == asset_item["id"]), None)
                if t_latest:
                    t_latest["actionMode"] = "generate"
                    remake_compare.remember_image(t_latest,url)
                    t_latest["boundImagePath"] = out_png
                    t_latest["boundImageUrl"] = url
                    t_latest["captionError"] = asset_item.get("captionError","")
                    t_latest["captionPending"] = not bool(asset_item.get("generatedCaption"))
                    if asset_item.get("generatedCaption"):
                        t_latest["promptDesc"] = asset_item["generatedCaption"]
                    t_latest["boundAssetNote"] = "已生成纯白底单物体实物图" if t_latest.get("category") == "prop" else "已生成差异化单图"
                self.save(latest)

        max_workers = min(len(targets), 6)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_worker, t): t for t in targets}
            for fut in as_completed(futs):
                t = futs[fut]
                try:
                    fut.result()
                except Exception as exc:
                    errors.append(f"{t.get('origName', t['id'])}：{exc}")

        final_state = self.load(session_id)
        if errors and len(errors) == len(targets):
            raise Rejected("；".join(errors))
        if errors:
            final_state["lastBatchErrors"] = errors
            self.save(final_state)
        return final_state

    # ---------- Step 2: Asset Card Wall mutations ----------
    def update_asset(self, session_id: str, asset_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        state = self.load(session_id)
        target = next((a for a in state["assets"] if a["id"] == asset_id), None)
        if not target:
            raise Rejected("未找到该素材卡片")
        for key in ("title", "actionMode", "boundAssetName", "boundAssetNote", "boundImagePath", "boundImageUrl", "boundLibraryId", "promptDesc", "segments", "addedActionBySegment"):
            if key in patch:
                target[key] = patch[key]
        if target.get("actionMode") in ("keep", "remove"):
            target["boundAssetName"] = ""
            target["boundImagePath"] = ""
            target["boundImageUrl"] = ""
            target["boundLibraryId"] = ""
        return self.save(state)

    def add_extra_role(
        self,
        session_id: str,
        *,
        name: str,
        segments: list[str],
        action_note: str = "",
        prompt_desc: str = "",
        image_path: str = "",
    ) -> dict[str, Any]:
        state = self.load(session_id)
        if not name.strip():
            raise Rejected("补入角色名称不能为空")
        valid_segs = [s for s in segments if any(seg["id"] == s for seg in state["segments"])]
        if not valid_segs:
            raise Rejected("请至少勾选 1 个要加入的片段")
        role_id = "asset_added_" + uuid.uuid4().hex[:6]
        state["assets"].append({
            "id": role_id,
            "category": "added_role",
            "title": f"补入角色 · {name.strip()}",
            "origName": "原片无此角色",
            "origFrameUrl": "",
            "actionMode": "replace",
            "boundAssetName": name.strip(),
            "boundAssetNote": "从项目资产库手工补入",
            "boundImagePath": image_path,
            "boundImageUrl": image_path if image_path.startswith("/api/") else "",
            "promptDesc": prompt_desc.strip() or f"{name.strip()}, added character appearing naturally in the scene",
            "segments": valid_segs,
            "isAddedRole": True,
            "addedActionBySegment": {s: action_note.strip() for s in valid_segs},
        })
        return self.save(state)

    def update_models(self, session_id: str, models: dict[str, str]) -> dict[str, Any]:
        with self._get_state_lock():
            state = self.load(session_id)
            for key, value in models.items():
                if isinstance(value, str) and (value.strip() or key in ("visionEffort", "writingEffort")):
                    state["models"][key] = value.strip()
            for role, key in (("vision", "visionModel"), ("writing", "promptModel")):
                if key in models or role + "Effort" in models:
                    self._resolve_role(state, role)
            return self.save(state)

    # ---------- Step 3: Build All-Image Ref2VA Prompts (no 9-grid, <= 9 images, strict label isolation) ----------
    def _standards(self,state):
        return json.loads(self.wb.store.read_blob(state["roleSnapshot"])) if state.get("roleSnapshot") else {}

    def _fixed_roles(self, state, bindings):
        standards = self._standards(state)
        pid = state.get("projectId")
        if "roleSnapshot" not in state and pid and hasattr(self.wb, "_current_baseline"):
            from .db import connect
            with connect(self.wb.db_path) as db:
                if db.execute("SELECT 1 FROM project WHERE id=?", (pid,)).fetchone():
                    baseline, _ = self.wb._current_baseline(db, pid, "characterStandard")
                    if baseline:
                        standards = json.loads(baseline[1])
        if not standards and "puggy" not in (state.get("projectName") or "").casefold():
            return []
        try:
            return fixedvideo.remake_rules(standards, bindings)
        except ValueError as exc:
            raise Rejected(str(exc)) from exc

    def _bind_prompt(self, state, entry, text):
        bindings = entry.get("bindings", [])
        fixed = entry.get("fixedRoles")
        if fixed is None:
            fixed = self._fixed_roles(state, bindings)
        try:
            if entry.get("assembly"):
                from .roleassembly import check
                for ref,binding in zip(entry["refs"],bindings,strict=True):
                    if binding["assetId"] != ref["assetVersionId"] or (binding.get("sha256") and
                            ref.get("sha256") and binding["sha256"] != ref["sha256"]):
                        raise ValueError("实投图片与本版素材顺序或指纹不符")
                check(dict(entry,txt=text),entry)
                entry = dict(entry,txt=text)
            else:
                text = fixedvideo.apply(text, fixed, "h3_official")
        except ValueError as exc:
            raise Rejected(str(exc)) from exc
        result = dict(entry, promptText=text, validation=validate_ref2va_prompt(text, len(bindings)))
        if fixed:
            result["fixedRoles"] = fixed
        return result

    def _write_segment_prompt_with_model(
        self,
        state: dict[str, Any],
        seg: dict[str, Any],
        bindings: list[dict[str, Any]],
        kept_assets: list[dict[str, Any]],
    ) -> str | None:
        """Invoke user's multimodal/writing executor to author a complete pure-English 6-section H3 Ref2VA prompt from saved segment observations."""
        executor, model_name = self._resolve_role(state, "writing")
        if executor is None:
            return None
        observation = (state.get("backgroundDescriptions") or {}).get(seg["id"]) or {}
        if observation.get("source") not in ("segment-mp4", "all-frames"):
            raise Rejected(f"{seg['id']} 缺少分段 MP4 分析记录")

        sid = seg["id"]
        dur = float(seg["duration"])
        orig_aspect = (state.get("video") or {}).get("aspect", "9:16")
        aspect = self._target_aspect(state)
        is_landscape = aspect in ("16:9", "4:3", "3:2", "21:9")
        orient_word = "Horizontal widescreen" if is_landscape else ("Square" if aspect == "1:1" else "Vertical")
        reframe_note = (
            f"\n- **ASPECT RATIO CONVERSION ({orig_aspect} -> {aspect})**: The original reference video is {orig_aspect}, "
            f"but the director wants the output video in **{orient_word} {aspect}**. Recompose every shot natively for {aspect} framing "
            "(expand the background environment naturally and stage characters cleanly across the full frame; NEVER add black pillarbox/letterbox bars)."
            if aspect != orig_aspect else ""
        )
        intervals = _two_second_intervals(dur)
        interval_lines = "\n".join(f"- {iv['tag']}" for iv in intervals)
        is_puggy = "puggy" in (state.get("projectName") or "").lower()

        binding_lines = []
        for b in bindings:
            extra = f" | Added role action for this segment: {b['addedAction']}" if b.get("addedAction") else ""
            binding_lines.append(
                f"- {b['subjectLabel']} (defined by {b['pictureLabel']}): category={b['category']}, "
                f"replaces original '{b.get('origName', '')}', target name='{b['name']}', "
                f"visual description='{b.get('promptDesc', b['name'])}'{extra}"
            )
        kept_lines = [
            f"- {a.get('origName', a['title'])} ({a.get('promptDesc', '')})"
            for a in kept_assets
        ]
        analysis = "\n".join(observation["lines"]) + "\n" + observation["soundscape"]

        cat_rule = (
            "- CRITICAL PUGGY ROOM RULE: Cats (MILO, LEO, or any cat) NEVER speak human words. "
            "Never assign a cat a human dialogue line. Cats use natural meows, purrs, chirps, and body language.\n"
            if is_puggy else ""
        )

        adaptation = state.get("adaptationPlan") or {}
        overall_concept = str(adaptation.get("overallConcept") or "").strip()
        seg_adaptation = str((adaptation.get("segmentPlans") or {}).get(sid) or "").strip()
        adaptation_block = ""
        if overall_concept or seg_adaptation:
            adaptation_block = (
                "Episode unified adaptation plan (continuity reference only — if any Bound Reference Image below "
                "was manually changed or replaced by the director, the Bound Reference Images ALWAYS take precedence):\n"
                + (f"- Overall concept: {overall_concept}\n" if overall_concept else "")
                + (f"- This segment ({sid}) adaptation: {seg_adaptation}\n" if seg_adaptation else "")
                + "\n"
            )

        prompt = (
            "You are an expert MiniMax Hailuo H3 (All-Image Ref2VA) video prompt director. "
            "Use the recorded visual observations from the source segment and write a complete, production-ready, **100% PURE ENGLISH** 6-section Ref2VA video prompt that faithfully recreates the segment's visual rhythm, camera framing, and physical action while seamlessly replacing the original subjects/scenes/props with the bound target assets.\n\n"
            f"Segment: {sid} | Duration: {dur:.1f}s | Target Aspect Ratio: {orient_word} {aspect} (Original: {orig_aspect}){reframe_note}\n"
            f"Director global instructions: {state.get('initialInstructions') or 'None'}\n\n"
            + adaptation_block
            + "If the source audio was not analyzed, never attribute dialogue or sounds to the original. Write designed sounds as target audio directions. Keep source-analysis caveats outside the generation prompt.\n"
            f"Observed events and audio evidence for this segment:\n{analysis}\n\n"
            "Bound Reference Images for THIS segment (strictly 1-to-1):\n"
            + ("\n".join(binding_lines) if binding_lines else "- None")
            + "\n\nUnreplaced original elements (describe naturally in English without image bindings):\n"
            + ("\n".join(kept_lines) if kept_lines else "- None")
            + "\n\nExact 2-second time slots to cover in detailed_description:\n"
            + interval_lines
            + "\n\nSTRICT NON-NEGOTIABLE RULES:\n"
            + fixedvideo.WRITER + "\n"
            + "Keep the bound Subject and Picture numbering. In retention_analysis state what the reference preserves, not audience attention.\n"
            "1. **100% PURE ENGLISH ONLY**: Zero Chinese characters anywhere in your output. Translate every Chinese target asset description into crisp, concrete visual English.\n"
            "2. **EXACT 6 SECTIONS**: Output plain text with these exact 6 headers in order: `subject_definitions:`, `summary:`, `retention_analysis:`, `detailed_description:`, `overall_soundscape:`, `non_diegetic_music:`.\n"
            "3. **STRICT LABEL ISOLATION, TARGET FIDELITY & CROSS-SEGMENT PROP CONSISTENCY**: `<Picture N>` may ONLY appear inside `subject_definitions:` (format: `<Subject N>: <concrete English appearance of ONE SINGLE fixed target asset>, defined by <Picture N>.`). **CRITICAL**: (a) Describe ONLY the TARGET replacement asset, NEVER copy the old original video's background or old prop appearance; (b) **NEVER write 'or' / multiple alternative options** (e.g., NEVER write 'blue basin or green basket' or 'green jujubes or golden dates' — commit to ONE single exact color, material, and shape that matches `<Picture N>` so cross-segment appearance stays 100% identical!). In ALL OTHER 5 sections, refer to them EXCLUSIVELY as `<Subject N>` — NEVER write `<Picture N>` outside `subject_definitions`, NEVER write `<Video 1>`, and NEVER call a replaced character/scene/prop by its old original name.\n"
            "4. **GENUINE 2-SECOND PROGRESSION**: In `detailed_description:`, start with a 1-sentence live-action cinematography/lighting style opener, then `[Shot 1]` (or `[Shot 1]`, `[Shot 2]` if there is a cut inside the segment), and write a **distinct, specific, non-repeating** visual action beat for EVERY 2-second slot listed above (total 300–480 words). Describe real camera framing, lens/lighting, subject posture, paw/hand interaction with props, facial expressions, and motion progression seen in the recorded visual observations.\n"
            "5. **NO ABSTRACT BUZZWORDS**: Describe concrete physical visuals and motions, not vague words like 'viral', 'cinematic masterpiece', or 'high retention'.\n"
            f"{cat_rule}"
            "6. **soundscape & NO BGM**: Write concrete diegetic foley/ambient sounds in `overall_soundscape:`. For `non_diegetic_music:`, ALWAYS write `N/A` (ALL segments MUST have NO background music regardless of the original video — independent BGM is handled separately only if the director chooses).\n"
            f"{H3_SOUND_TIMING}\n"
            "Return JSON with field `promptText` containing the complete 6-section English prompt."
        )
        schema = {
            "type": "object",
            "properties": {
                "promptText": {"type": "string"},
            },
            "required": ["promptText"],
            "additionalProperties": False,
        }
        from .executors.base import ExecRequest
        from .roleassembly import LEGACY_GUIDE as GUIDE, paired
        modern = paired(self._standards(state))
        if modern:
            prompt = (GUIDE + "\n按下列每个两秒窗口分别交一项，最后一项按剩余时长。每个事件另交 visible 数组，"
                      "写实际同框的固定角色键，画外、道具归属除外。全单图，配乐关闭。\n" + cat_rule + reframe_note
                      + adaptation_block + analysis + "\n" + interval_lines + "\n" + state.get("initialInstructions","")
                      + json.dumps([dict(asset=b["assetId"],name=b["name"],category=b["category"],action=b.get("addedAction"))
                                    for b in bindings],ensure_ascii=False)
                      + "\n固定角色键 " + json.dumps([r["role"] for r in self._fixed_roles(state,bindings)]))
        workdir = self._dir(state["id"]) / "prompt_runs" / sid
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            outcome = self._model_call(state, "writing", executor, ExecRequest(
                run_id=f"rmk_pr_{sid}_{uuid.uuid4().hex[:6]}",
                purpose="create",
                kind="draft",
                prompt=prompt,
                schema=schema, reply_format="text-v2",
                session_mode="ephemeral",
                workdir=workdir,
                model=model_name,
                timeout=180,
            ))
            if not outcome.ok:
                raise Rejected(f"{sid} 提示词：{outcome.diagnostic}")
            if outcome.ok and isinstance(outcome.structured, dict):
                if modern:
                    return outcome.structured if "draft" in outcome.structured else json.loads(outcome.structured["promptText"])
                txt = str(outcome.structured.get("promptText") or "").strip()
                if txt and "subject_definitions:" in txt and "detailed_description:" in txt:
                    return txt
        except Rejected:
            raise
        except Exception:
            return None
        return None

    def _build_single_segment_prompt(self, state: dict[str, Any], seg: dict[str, Any]) -> dict[str, Any]:
        sid = seg["id"]
        bg_descs = state.get("backgroundDescriptions", {})
        if (bg_descs.get(sid) or {}).get("source") not in ("segment-mp4", "all-frames"):
            clip = Path(seg.get("clipPath") or "")
            if not clip.is_file():
                raise Rejected(f"{sid} 缺少原片分段 MP4")
            previous = dict(bg_descs)
            self._recognize_with_model(state, [(sid, clip)])
            bg_descs = {**previous, **state["backgroundDescriptions"]}
            state["backgroundDescriptions"] = bg_descs
        all_bound_candidates = [
            a for a in state["assets"]
            if sid in (a.get("segments") or []) and a.get("actionMode") in ("replace", "generate")
        ]
        from .roleassembly import paired
        standards = self._standards(state)
        if paired(standards):
            names = {name.casefold():key for key,r in standards["roles"].items()
                     for name in [key,r.get("name"),*r.get("aliases",[])] if name}
            required = []
            for a in all_bound_candidates:
                if a.get("category") not in ("character","added_role"):
                    continue
                key = names.get((a.get("boundAssetName") or a.get("title") or "").casefold())
                if not key:
                    continue
                digest = standards["roles"][key].get("sha256")
                if not digest or (a.get("boundImageUrl") or "").removeprefix("/api/blob/") != digest:
                    raise Rejected(f"{key} 缺少本集标准身份原图，补充图不能替代")
                required.append(a["id"])
        if len(all_bound_candidates) > MAX_REF_IMAGES:
            from . import remake_plan
            bound_assets = remake_plan.select_segment_references(
                self, state, seg, all_bound_candidates, max_images=MAX_REF_IMAGES
            )
        else:
            bound_assets = all_bound_candidates
        if paired(standards) and set(required)-{a["id"] for a in bound_assets}:
            raise Rejected("全单图上限不能挤掉固定角色身份原图")
        kept_assets = [
            a for a in state["assets"]
            if sid in (a.get("segments") or []) and a.get("actionMode") == "keep"
        ]

        bindings = []
        for idx, a in enumerate(bound_assets, 1):
            pic_label = f"<Picture {idx}>"
            subj_label = f"<Subject {idx}>"
            added_act = (a.get("addedActionBySegment") or {}).get(sid, "") if a.get("isAddedRole") else ""
            # Prefer target library asset description when bound from project library (so old original scene/prop text never leaks)
            target_desc = a.get("promptDesc") or a["title"]
            fixed_names = {r["name"].lower() for r in PUGGY_FIXED_ROLES}
            bname = (a.get("boundAssetName") or "").strip()
            bnote = (a.get("boundAssetNote") or "").strip()
            if a.get("boundLibraryId") and bname.lower() not in fixed_names:
                target_desc = f"{bname} — {bnote}" if (bnote and bnote != "项目资产库绑定") else (bname or target_desc)
            bindings.append({
                "pictureLabel": pic_label,
                "subjectLabel": subj_label,
                "assetId": a["id"],
                "name": bname or a["title"],
                "origName": a.get("origName") or "",
                "category": a["category"],
                "imagePath": a.get("boundImagePath", ""),
                "imageUrl": a.get("boundImageUrl", ""),
                "promptDesc": target_desc,
                "addedAction": added_act,
            })
        fixed = self._fixed_roles(state, bindings)
        for role in fixed:
            binding = bindings[int(role["label"][2:]) - 1]
            binding["promptDesc"] = role["text"]
            if role["source"]:
                binding["promptDesc"] += " Project video standard: " + role["source"] + role.get("pairSource", "")
        ai_prompt_text = self._write_segment_prompt_with_model(state, seg, bindings, kept_assets)

        if not ai_prompt_text:
            raise Rejected(f"{sid} 写文字型号未返回有效分段提示词，保留原稿")
        if isinstance(ai_prompt_text,dict) and "draft" in ai_prompt_text:
            from . import roleassembly
            from .promptassembly import assemble
            windows = [dict(id=str(i),duration_ms=round((v["t1"]-v["t0"])*1000))
                       for i,v in enumerate(_two_second_intervals(seg["duration"]))]
            raw = ai_prompt_text["draft"]
            raw["music"]="N/A"
            try:
                scopes = {r["role"]:[w["id"] for w,event in zip(windows,raw["events"],strict=True)
                                      if r["role"] in event["visible"]] for r in fixed}
                labels = {r["role"]:r["label"] for r in fixed if scopes[r["role"]]}
                fixed = fixedvideo.rules(self._standards(state),labels,scopes=scopes)
                refs = [dict(assetVersionId=b["assetId"],kind="image",grid=False,label=f"图片{i}",
                             sha256=b.get("sha256") or b.get("imageUrl","").removeprefix("/api/blob/") or None)
                        for i,b in enumerate(bindings,1)]
                spec = dict(prompt_format="h3_official",refs=refs,assembly=roleassembly.scaffold(fixed,refs,windows))
                result = assemble(dict(draft=raw),spec)
            except (ValueError,KeyError,TypeError) as exc:
                raise Rejected(f"{sid} 出镜范围、素材或事件不符：{exc}") from exc
            kept = [{k:v for k,v in b.items() if k not in ("promptDesc","addedAction","origName")} for b in bindings]
            return self._bind_prompt(state,dict(result,bindings=kept,segmentId=sid,duration=seg["duration"],
                                    fixedRoles=fixed,aiWritten=True),result["txt"])
        prompt_text = ai_prompt_text

        # Director rule: ALL remake segment prompts MUST have NO BGM (non_diegetic_music: N/A)
        from . import officialh3
        prompt_text = officialh3.set_audio(prompt_text, {"bgm": False}, False)

        # Strip internal helper keys before storing bindings
        clean_bindings = [
            {
                "pictureLabel": b["pictureLabel"],
                "subjectLabel": b["subjectLabel"],
                "assetId": b["assetId"],
                "name": b["name"],
                "category": b["category"],
                "imagePath": b["imagePath"],
                "imageUrl": b["imageUrl"],
            }
            for b in bindings
        ]
        return self._bind_prompt(state, {
            "segmentId": sid,
            "duration": seg["duration"],
            "bindings": clean_bindings,
            "fixedRoles": fixed,
            "aiWritten": bool(ai_prompt_text),
        }, prompt_text)

    def build_prompts(self, session_id: str) -> dict[str, Any]:
        with (self._dir(session_id)/"prompt-build.lock").open("a") as lock:
            try:
                fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                raise Rejected("本集正在生成分段提示词")
            return self._build_prompts(session_id)

    def _build_prompts(self, session_id: str) -> dict[str, Any]:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        state = self.load(session_id)

        segments = list(state["segments"])
        # Resume only unfinished entries after a partial build. An explicit new build after completion rewrites the set.
        prior = state.get("promptBuild") or {}
        stamp = hashlib.sha256(canonical([state["segments"],state["assets"],state.get("initialInstructions"),
                                  state.get("adaptationPlan"),
                                  state["models"].get("promptModel"),state["models"].get("writingEffort")])).hexdigest()
        done = set(prior.get("done",[])) if prior.get("stamp")==stamp else set()
        pending = [seg for seg in segments if seg["id"] not in done]
        errors = []
        with ThreadPoolExecutor(max_workers=max(1,min(5,len(pending)))) as pool:
            jobs = {pool.submit(self._build_single_segment_prompt,dict(state),seg):seg["id"] for seg in pending}
            for job in as_completed(jobs):
                sid = jobs[job]
                try:
                    prompt = job.result()
                except Exception as exc:
                    errors.append(f"{sid}：{exc}")
                    continue
                with self._get_state_lock():
                    latest = self.load(session_id)
                    latest.setdefault("prompts",{})[sid] = prompt
                    done.add(sid)
                    latest["promptBuild"] = dict(stamp=stamp,done=sorted(done))
                    self.save(latest)
        if errors:
            raise Rejected("已保留成功段及原稿。"+"；".join(errors))
        with self._get_state_lock():
            latest = self.load(session_id)
            latest["prompts"] = {seg["id"]:latest["prompts"][seg["id"]] for seg in segments}
            latest.pop("promptBuild",None)
            latest["step"] = max(3,latest.get("step",1))
            return self.save(latest)

    def regenerate_segment_prompt(self, session_id: str, segment_id: str) -> dict[str, Any]:
        state = self.load(session_id)
        seg = next((s for s in state["segments"] if s["id"] == segment_id), None)
        if not seg:
            raise Rejected(f"未找到分段 {segment_id}")
        entry = self._build_single_segment_prompt(state, seg)
        latest = self.load(session_id)
        latest.setdefault("prompts", {})[segment_id] = entry
        latest["step"] = max(latest.get("step", 3), 3)
        return self.save(latest)

    def update_prompt(self, session_id: str, segment_id: str, prompt_text: str) -> dict[str, Any]:
        state = self.load(session_id)
        if segment_id not in state["prompts"]:
            raise Rejected(f"未找到分段 {segment_id} 的提示词")
        entry = state["prompts"][segment_id]
        state["prompts"][segment_id] = self._bind_prompt(state, entry, prompt_text)
        return self.save(state)

    # ---------- AI Director Assistant Chat (Step 3 & Step 4: Summarize, Local Edit, Global Edit) ----------
    def _apply_prompt_edit_with_model(
        self,
        state: dict[str, Any],
        segment_id: str,
        instruction: str,
        explain: bool = False,
    ) -> dict[str, Any] | None:
        from . import officialh3
        from .executors.base import ExecRequest

        entry = (state.get("prompts") or {}).get(segment_id)
        if not entry:
            return None
        executor, model_name = self._resolve_role(state, "writing")
        if executor is None:
            return None

        bindings = entry.get("bindings") or []
        binding_desc = "\n".join(
            f"- {b['subjectLabel']} (defined by {b['pictureLabel']}): {b['name']} [{b['category']}]"
            for b in bindings
        )
        is_puggy = "puggy" in (state.get("projectName") or "").lower()
        cat_rule = "- PUGGY ROOM RULE: Cats NEVER speak human words (no (S1) or <d> tags; only natural meows/purrs).\n" if is_puggy else ""

        prompt = (
            "You are an expert MiniMax Hailuo H3 (All-Image Ref2VA) prompt editor. "
            f"{fixedvideo.WRITER}\n"
            "Apply the director's exact edit instruction to this segment's existing 6-section English H3 prompt while keeping all unrelated parts intact.\n\n"
            f"Segment: {segment_id} ({entry.get('duration', 10.0):.1f}s)\n"
            f"Bound Reference Images for this segment (DO NOT alter picture/subject numbering):\n{binding_desc or '- None'}\n\n"
            f"DIRECTOR EDIT INSTRUCTION:\n{instruction}\n\n"
            f"EXISTING PROMPT:\n{entry.get('promptText', '')}\n\n"
            "STRICT RULES:\n"
            "1. 100% PURE ENGLISH ONLY (zero Chinese characters anywhere).\n"
            "2. Keep the exact 6 sections (`subject_definitions:`, `summary:`, `retention_analysis:`, `detailed_description:`, `overall_soundscape:`, `non_diegetic_music:`).\n"
            "3. STRICT LABEL ISOLATION: `<Picture N>` ONLY inside `subject_definitions:`; all other sections use ONLY `<Subject N>`.\n"
            "4. `non_diegetic_music:` MUST ALWAYS remain `N/A`.\n"
            "5. Never use 'or' / multiple alternative options in `subject_definitions`.\n"
            f"{cat_rule}"
            f"{H3_SOUND_TIMING}\n"
            "Return JSON with field `promptText` containing the complete revised 6-section English prompt."
        )
        schema = {
            "type": "object",
            "properties": {"promptText": {"type": "string"}},
            "required": ["promptText"],
            "additionalProperties": False,
        }
        if entry.get("lockedHeader"):
            prompt = ("Edit only the supplied editable section. Return it in promptText without the fixed opening. "
                      "Keep every existing reference, shot boundary, time, spoken line and sign unchanged. "
                      "Keep appearance changes before summary. Never describe looks in shots. "
                      "Keep non_diegetic_music as N/A.\n"+instruction+"\n"+entry["promptText"][len(entry["lockedHeader"]):])
        if explain:
            prompt += "\nIn changeNote explain in Chinese which original sentence changed, and why."
            schema["properties"]["changeNote"] = {"type":"string"}
            schema["required"].append("changeNote")
        workdir = self._dir(state["id"]) / "prompt_edits" / segment_id
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            outcome = self._model_call(state, "writing", executor, ExecRequest(
                run_id=f"rmk_ed_{segment_id}_{uuid.uuid4().hex[:6]}",
                purpose="create",
                kind="draft",
                prompt=prompt,
                schema=schema, reply_format="legacy-v1" if explain else "text-v2",
                session_mode="ephemeral",
                workdir=workdir,
                model=model_name,
                timeout=180,
                follow_background_receipt=explain,
            ))
            if outcome.ok and isinstance(outcome.structured, dict):
                txt = str(outcome.structured.get("promptText") or "").strip()
                if entry.get("lockedHeader") and txt and not txt.startswith("subject_definitions:"):
                    txt=entry["lockedHeader"]+txt
                if txt and "subject_definitions:" in txt and "detailed_description:" in txt:
                    txt = officialh3.set_audio(txt, {"bgm": False}, False)
                    updated = self._bind_prompt(state, entry, txt)
                    updated["aiWritten"] = True
                    if not updated["validation"]["ok"]:
                        raise Rejected("；".join(updated["validation"]["errors"]))
                    if explain:
                        updated["changeNote"] = str(outcome.structured.get("changeNote") or "").strip()
                    return updated
            raise Rejected(outcome.diagnostic or "写文字型号未返回有效修改稿")
        except Rejected:
            raise
        except Exception as exc:
            raise Rejected(f"{segment_id} 修改提示词失败：{exc}") from exc

    def chat_with_assistant(self, session_id: str, message: str, current_segment_id: str | None = None,
                            image_id: str | None = None, turn_id: str = "") -> dict[str, Any]:
        from concurrent.futures import ThreadPoolExecutor
        from .executors.base import ExecRequest

        msg = message.strip()
        if not msg:
            raise Rejected("请输入您想让 AI 助手总结或修改的内容")

        state = self.load(session_id)
        prompts_map = state.get("prompts") or {}

        segments = {seg["id"]: seg for seg in state.get("segments", [])}
        image_id, image = remake_compare.assistant_image(self, state, image_id)
        key = hashlib.sha256(canonical([turn_id, current_segment_id, image_id, msg])).hexdigest() if turn_id else None
        if key and any(m.get("requestKey") == key for m in state.get("assistantChat", [])):
            return state

        executor, model_name = self._resolve_role(state, "writing")
        if executor is None:
            raise Rejected("当前工作台未配置可用的对话模型")

        history = list(state.get("assistantChat") or [])
        recent_hist = "\n".join(
            f"{'导演' if h.get('role') == 'user' else 'AI助手'}（{h.get('viewedSegments') or h.get('segmentId') or ''}）: {h.get('text', '')[:1800]}"
            for h in history[-6:]
        )

        seg_digests = []
        for seg in state.get("segments") or []:
            sid = seg["id"]
            p = prompts_map.get(sid) or {}
            txt = str(p.get("promptText") or "")
            bnames = [f"{b['subjectLabel']}={b['name'][:18]}" for b in (p.get("bindings") or [])]
            seg_digests.append(
                f"### {sid} ({seg.get('label', sid)}, {seg['duration']:.1f}s)\n"
                f"绑定: {', '.join(bnames)}\n提示词: {txt or '尚未生成'}"
            )

        router_prompt = (
            "你是 AI 导演工作台（拉片模式）的专属 AI 导演助手。导演正在拉片工作区与你对话。\n"
            "按本轮要求组织答复、看画面或改词：\n"
            "1. **问答与总结（mode='answer'）**：当导演让你总结剧情、查某角色（如女主人）做了什么、检查跨段道具一致性或提建议时，直接用自然通俗的大白话中文回答，edits 留空数组。\n"
            "2. **局部或全局修改提示词（mode='edit'）**：只有导演本轮明确要求执行修改（包括明确采用刚才建议）才可改词；问怎么改、给建议、举例、暂不改都只回答。明确要求改某 1 段、改指定几段、或全局统一修改全部相关段时，在 `edits` 中精准列出需要修改的每个 `segmentId` 及该段的具体可执行修改指令（用中文写清楚具体怎么改），同一段的多处修改合并为一条指令。editQuote 逐字摘录导演本轮要求执行修改的原话，问答时留空。历史对话只帮助理解指代。reply 不预称已修改或已看到画面。\n\n"
            f"当前剧集：{state.get('title')}（{state.get('projectName')}，共 {len(state.get('segments') or [])} 段）\n"
            "3. 需要看原片画面、核对画面与改编安排或对照结果图时，在 views 逐段填写 segmentId 和本段要核对的 question。"
            "只问已有文字、直接改词或采用已给的建议时无需再看原片。不能从画面推测原声。"
            "明确点名的段优先；页面上下文只解释‘这段’，不得限制其他段。全片要求按涉及的各段处理。"
            "判断有时间要求的声音是否已改到位，要核对 detailed_description 中对应时段的正文；只有 overall_soundscape 提到仍需改词。"
            "指代不清且从对话和页面无法确定时用 reply 问清楚。查看和改写分别决定，提及某段不等于要修改。"
            "如需画面才能作答，把问题交给看画面型号，reply 只回答有文字依据的部分。\n"
            f"页面当前段：{current_segment_id or '全片总览'}；本轮附结果图：{'有' if image else '无'}。\n"
            f"最近对话记录：\n{recent_hist or '无'}\n\n"
            f"全片分段提示词总览：\n" + "\n\n".join(seg_digests) + "\n\n"
            f"导演最新指令：{msg}\n\n"
            "请严格返回 JSON：{mode: 'answer'|'edit', reply: '大白话中文回复', editQuote: '本轮原话或空串', edits: [{segmentId, instruction}], views: [{segmentId, question}]}。"
        )
        schema = {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["answer", "edit"]},
                "reply": {"type": "string"},
                "editQuote": {"type": "string"},
                "views": {
                    "type": "array", "items": {"type": "object", "additionalProperties": False,
                        "properties": {"segmentId": {"type": "string"}, "question": {"type": "string"}},
                        "required": ["segmentId", "question"]},
                },
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "segmentId": {"type": "string"},
                            "instruction": {"type": "string"},
                        },
                        "required": ["segmentId", "instruction"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["mode", "reply", "editQuote", "edits", "views"],
            "additionalProperties": False,
        }
        workdir = self._dir(state["id"]) / "assistant_runs"
        workdir.mkdir(parents=True, exist_ok=True)
        outcome = self._model_call(state, "writing", executor, ExecRequest(
            run_id="rmk_chat_" + uuid.uuid4().hex[:8],
            purpose="create",
            kind="draft",
            prompt=router_prompt,
            schema=schema,
            session_mode="ephemeral",
            workdir=workdir,
            model=model_name,
            timeout=120,
        ))
        if not outcome.ok or not isinstance(outcome.structured, dict):
            raise Rejected(f"AI 助手暂时未能响应：{outcome.diagnostic or '请重试'}")

        plan = outcome.structured
        mode = plan.get("mode", "answer")
        reply_text = str(plan.get("reply") or "").strip()
        edits: dict[str, list[str]] = {}
        quote = str(plan.get("editQuote") or "").strip()
        if mode == "edit" and quote and quote in msg:
            for edit in plan.get("edits") or []:
                instruction = edit["instruction"].strip()
                if instruction:
                    edits.setdefault(edit["segmentId"], []).append(instruction)

        views: dict[str, list[str]] = {}
        for view in plan.get("views") or []:
            views.setdefault(view["segmentId"], []).append(view["question"])
        observations = {}
        failures = {}
        for sid, questions in views.items():
            if sid not in segments:
                failures[sid] = "本集没有这一段"
                continue
            try:
                observations[sid] = remake_compare.inspect_assistant_segment(
                    self, state, segments[sid], image, "\n".join(questions), turn_id)
            except Rejected as exc:
                failures[sid] = str(exc)

        def write_segment(sid):
            instruction = "\n".join(edits[sid])
            if sid in observations:
                instruction += "\n本段画面观察：" + observations[sid]
            return self._apply_prompt_edit_with_model(state, sid, instruction)

        for sid in edits:
            if sid not in prompts_map or sid not in segments:
                failures[sid] = "该段没有可修改的提示词"
        targets = [sid for sid in edits if sid not in failures]
        results = {}
        if targets:
            with ThreadPoolExecutor(max_workers=min(5, len(targets))) as pool:
                pending = {sid: pool.submit(write_segment, sid) for sid in targets}
                for sid, future in pending.items():
                    try:
                        result = future.result()
                        if result:
                            results[sid] = result
                        else:
                            failures[sid] = "改词未完成"
                    except Rejected as exc:
                        failures[sid] = str(exc)

        with self._get_state_lock():
            latest = self.load(session_id)
            chat = latest.setdefault("assistantChat", [])
            if key and any(m.get("requestKey") == key for m in chat):
                return latest
            modified = []
            for sid, result in results.items():
                if latest.get("prompts", {}).get(sid) != prompts_map[sid]:
                    failures[sid] = "提示词已被编辑，请基于最新稿重试"
                else:
                    if result["promptText"] != prompts_map[sid]["promptText"]:
                        latest["prompts"][sid] = result
                        modified.append(sid)
            parts = [reply_text] if reply_text else []
            parts.extend(f"{segments[sid]['label']}原片：{answer}" for sid, answer in observations.items())
            parts.extend(f"{segments[sid]['label']}已改词：{'；'.join(edits[sid])}" for sid in modified)
            parts.extend(f"{segments[sid]['label']}返回的提示词与保存稿相同，本次没有改动。"
                         for sid in results if sid not in modified and sid not in failures)
            parts.extend(f"{sid} 未完成：{error}" for sid, error in failures.items())
            if mode == "edit" and not edits:
                parts.append("本轮未修改提示词，请说明要执行的改动。")
            stamp = _now()
            image_segment = next(iter(views)) if image and len(views) == 1 else None
            chat.extend([
                dict(id="u_"+uuid.uuid4().hex[:8], role="user", text=msg, imageId=image_id,
                     segmentId=image_segment, createdAt=stamp),
                dict(id="a_"+uuid.uuid4().hex[:8], role="assistant", text="\n\n".join(parts) or "已收到。",
                     imageId=image_id, segmentId=image_segment, viewedSegments=list(observations),
                     requestKey=key, modifiedSegments=modified, createdAt=stamp),
            ])
            latest["assistantChat"] = chat[-40:]
            return self.save(latest)

    # ---------- Shared helper: Resolve real image bytes for any bound asset (library blob or generated PNG) ----------
    def _resolve_asset_image_bytes(self, asset: dict[str, Any]) -> tuple[bytes, str, str]:
        """Return (raw_bytes, filename_with_ext, sha256) for a bound asset."""
        # 1. Local generated asset file path
        bpath = str(asset.get("boundImagePath") or "").strip()
        if bpath:
            p = Path(bpath)
            if p.is_file():
                raw = p.read_bytes()
                return raw, p.name, hashlib.sha256(raw).hexdigest()
        # 2. Local generated asset by convention under session assets/
        aid = str(asset.get("id") or "")
        burl = str(asset.get("boundImageUrl") or "").strip()
        if "/api/blob/" in burl:
            sha = burl.split("/api/blob/", 1)[1].split("?", 1)[0].strip()
            blob_p = self.data_root / "blobs" / "sha256" / sha[:2] / sha
            if self.wb and hasattr(self.wb, "store") and hasattr(self.wb.store, "blob_path"):
                blob_p = self.wb.store.blob_path(sha)
            if blob_p.is_file():
                raw = blob_p.read_bytes()
                ext = ".png"
                if raw[:3] == b"\xff\xd8\xff":
                    ext = ".jpg"
                elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
                    ext = ".webp"
                safe_name = re.sub(r"[^\w\-\u4e00-\u9fff]+", "_", str(asset.get("boundAssetName") or aid))[:48] or aid
                return raw, f"{safe_name}_{sha[:8]}{ext}", hashlib.sha256(raw).hexdigest()
        raise Rejected(f"素材「{asset.get('boundAssetName') or asset.get('title') or aid}」缺少实体图片文件，请先选图或生成单图")

    # ---------- H3 Canvas Studio Project Package Export (.h3project.zip) ----------
    def export_h3_canvas_package(self, session_id: str, segment_ids: list[str] | None = None) -> dict[str, Any]:
        """Build and verify a 100% H3 Canvas Studio compatible .h3project.zip package."""
        import secrets
        import zipfile
        from datetime import datetime
        from . import h3export, officialh3

        state = self.load(session_id)
        prompts_map = state.get("prompts") or {}
        if not prompts_map:
            raise Rejected("尚未生成第 3 步提示词，请先生成提示词后再导出 H3 画布项目包")

        segs = [
            s for s in state["segments"]
            if (not segment_ids or s["id"] in set(segment_ids)) and s["id"] in prompts_map
        ]
        if not segs:
            raise Rejected("没有可导出的有效分段")

        assets_by_id = {a["id"]: a for a in state.get("assets") or []}
        canonical_by_sha: dict[str, dict[str, Any]] = {}
        files: dict[str, bytes] = {}
        packed_assets: list[dict[str, Any]] = []
        kinds: dict[str, str] = {}

        def _register_asset(asset_dict: dict[str, Any]) -> str:
            raw, fname, sha = self._resolve_asset_image_bytes(asset_dict)
            if sha in canonical_by_sha:
                return canonical_by_sha[sha]["id"]
            ext = Path(fname).suffix.lower()
            if ext not in h3export.EXTENSIONS["image"]:
                ext = ".png"
                fname = Path(fname).stem + ".png"
            rel_path = f"assets/{len(packed_assets) + 1:04d}{ext}"
            origin = "reuse" if asset_dict.get("boundLibraryId") else "new"
            entry = {
                "id": asset_dict["id"],
                "path": rel_path,
                "name": fname,
                "kind": "image",
                "sha256": sha,
                "origin": origin,
                "version": "v1",
            }
            canonical_by_sha[sha] = entry
            files[rel_path] = raw
            packed_assets.append(entry)
            kinds[entry["id"]] = "image"
            return entry["id"]

        aspect = self._target_aspect(state)

        packed_segments: list[dict[str, Any]] = []
        for seg in segs:
            sid = seg["id"]
            p_entry = prompts_map[sid]
            bindings = list(p_entry.get("bindings") or [])
            if not bindings:
                raise Rejected(f"{seg.get('label', sid)} 尚未绑定任何参考单图，无法打包进 H3 画布")
            if len(bindings) > MAX_REF_IMAGES:
                raise Rejected(f"{seg.get('label', sid)} 绑定单图超过 {MAX_REF_IMAGES} 张上限")

            refs = []
            seen_aids: set[str] = set()
            for idx, b in enumerate(bindings, 1):
                src_asset = assets_by_id.get(b["assetId"])
                if not src_asset:
                    raise Rejected(f"{seg.get('label', sid)} 引用的素材 {b['assetId']} 不存在")
                canon_id = _register_asset(src_asset)
                if canon_id in seen_aids:
                    continue
                seen_aids.add(canon_id)
                refs.append({"assetId": canon_id, "label": f"图片{len(refs) + 1}"})

            # Translate <Picture N> -> 图片N so H3 Canvas Studio parses native reference chips cleanly
            pkg_prompt = officialh3.package_text(str(p_entry.get("promptText") or "").strip())
            dur_int = max(5, min(15, int(round(float(seg.get("duration") or 10.0)))))
            packed_seg = {
                "id": sid,
                "title": seg.get("label") or sid,
                "prompt": pkg_prompt,
                "params": {
                    "resolution": "default",
                    "audio": True,
                    "candidates": 1,
                    "seed": None,
                    "instanceType": "default",
                    "ratio": aspect,
                    "duration": dur_int,
                },
                "refs": refs,
            }
            try:
                h3export.check_prompt(packed_seg, kinds)
            except ValueError as exc:
                raise Rejected(f"H3 画布校验未通过：{exc}") from exc
            packed_segments.append(packed_seg)

        title = (state.get("title") or session_id).strip()[:100]
        manifest_sha = hashlib.sha256(canonical({"sessionId": session_id, "segments": packed_segments, "assets": packed_assets})).hexdigest()
        package = {
            "schemaVersion": 1,
            "scope": "episode" if len(packed_segments) == len(state["segments"]) else "segments",
            "episodeId": session_id,
            "title": title,
            "manifestSha256": manifest_sha,
            "assets": packed_assets,
            "segments": packed_segments,
        }

        export_dir = self._dir(session_id) / "exports"
        export_dir.mkdir(exist_ok=True)
        safe_stem = re.sub(r"[^\w\-\u4e00-\u9fff]+", "_", title)[:60] or session_id
        suffix = "整集" if package["scope"] == "episode" else "-".join(s["id"] for s in packed_segments)
        filename = f"{safe_stem}_{suffix}_{datetime.now():%Y%m%d_%H%M%S}_{secrets.token_hex(3)}.h3project.zip"
        out_zip = export_dir / filename
        tmp_zip = export_dir / (filename + ".partial")
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                zf.writestr("project.json", json.dumps(package, ensure_ascii=False))
                for rel_name, content in files.items():
                    zf.writestr(rel_name, content)
            h3export.verify_zip(tmp_zip, package)
            tmp_zip.replace(out_zip)
        except Exception as exc:
            tmp_zip.unlink(missing_ok=True)
            raise Rejected(f"生成 H3 画布项目包失败：{exc}") from exc

        state["h3Package"] = {
            "filename": filename,
            "path": str(out_zip),
            "segmentCount": len(packed_segments),
            "assetCount": len(packed_assets),
            "sizeBytes": out_zip.stat().st_size,
            "createdAt": _now(),
        }
        return self.save(state)

    # ---------- Step 4: Real RunningHub H3 Video Generation (using default/selected RunningHub Key) ----------
    def _resolve_runninghub_account(self, state: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """Return (account_dict_with_key, h3_workflow_id) from VideoQueue, preferring user's selected/default key."""
        from .videoqueue import VideoQueue
        from . import onlineworkflows

        vq = VideoQueue(self.data_root)
        preferred = (state.get("models") or {}).get("videoChannel") or ""
        with vq.db() as db:
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT name,site,instance,capacity,pool,pool_capacity,fingerprint,is_default FROM account ORDER BY is_default DESC, name"
                ).fetchall()
            ]
            wf_row = db.execute("SELECT workflow FROM online_workflow WHERE kind='h3'").fetchone()
            workflow_id = wf_row[0] if wf_row else onlineworkflows.DEFAULTS["h3"]

        if preferred and preferred not in ("h3-ref2va", "default"):
            chosen = next((a for a in rows if a["name"] == preferred), None)
        else:
            chosen = rows[0] if rows else None
        key = vq.key(chosen) if chosen else None
        return (dict(chosen, key=key) if key else None), workflow_id

    _state_lock = None
    _account_sems: dict[str, Any] = {}

    def _get_state_lock(self):
        import threading
        if RemakeStore._state_lock is None:
            RemakeStore._state_lock = threading.Lock()
        return RemakeStore._state_lock

    def _get_account_sem(self, account: dict[str, Any]):
        import threading
        key = str(account.get("pool") or account.get("name") or "default")
        cap = int(account.get("pool_capacity") or account.get("capacity") or 3)
        cap = max(1, min(cap, 200))
        cache_key = f"{key}:{cap}"
        with self._get_state_lock():
            sem = RemakeStore._account_sems.get(cache_key)
            if sem is None:
                sem = threading.BoundedSemaphore(cap)
                RemakeStore._account_sems[cache_key] = sem
            return sem

    def _run_h3_segment_worker(self, session_id: str, segment_id: str, version_no: int, account: dict[str, Any], workflow_id: str) -> None:
        run = remake_compare.run_dir(self, session_id, segment_id, version_no)
        run.mkdir(parents=True,exist_ok=True)
        with (run/"worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock.fileno(),fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            self._run_h3_segment_locked(session_id,segment_id,version_no,account,workflow_id)

    def _run_h3_segment_locked(self, session_id, segment_id, version_no, account, workflow_id):
        """Background worker matching VideoQueue discipline: concurrency cap, live timing, upload/capacity/download retries, and zero duplicate submission."""
        import secrets
        import httpx
        from .h3online import RunningHub, overrides
        from .cloudtask import (fetch_output, GenerationTimedOut, VIDEO_GENERATION_TIMEOUT, VIDEO_WAIT_MESSAGE)

        sdir = self._dir(session_id)
        vdir = sdir / "generated_videos"
        vdir.mkdir(exist_ok=True)
        run_dir = vdir / f"{segment_id}_R{version_no:02d}_run"
        run_dir.mkdir(exist_ok=True)
        receipt_path = run_dir / "trial.json"
        out_mp4 = vdir / f"{segment_id}_R{version_no:02d}.mp4"
        sem = self._get_account_sem(account)

        def _patch_video(patch: dict[str, Any]) -> None:
            with self._get_state_lock():
                st = self.load(session_id)
                cur = st.setdefault("videos", {}).setdefault(segment_id, {"segmentId": segment_id, "version": version_no, "versionLabel": f"R{version_no:02d}"})
                if int(cur.get("version", version_no)) != version_no:
                    return
                cur.update(patch)
                self.save(st)

        started_at = time.time()
        with self._get_state_lock():
            st0 = self.load(session_id)
            v0 = (st0.get("videos") or {}).get(segment_id) or {}
            if v0.get("startedAt"):
                started_at = float(v0["startedAt"])

        with sem:
            try:
                trial = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.is_file() else {"files": {}, "seed": secrets.randbelow(2**50)}
                # Only a director action can retire a failed task. Restart is receive-only.
                if trial.get("cloudFailed"):
                    raise ValueError("原任务已失败或取消，请手动重新生成本段")

                # Recovery uses the original receipt even if the project cards have since changed.
                if not trial.get("taskId"):
                    state = self.load(session_id)
                    seg = next((s for s in state["segments"] if s["id"] == segment_id), None)
                    snapshot_file = run_dir/"input.json"
                    snapshot = remake_compare.read(snapshot_file) if snapshot_file.is_file() else {}
                    p_entry = snapshot.get("prompt") or (state.get("prompts") or {}).get(segment_id)
                    seg = snapshot.get("segment") or seg
                    if not seg or not p_entry:
                        raise ValueError("缺少该分段提示词，请先完成第 3 步")
                    bindings = list(p_entry.get("bindings") or [])
                    if not bindings:
                        raise ValueError("该分段没有绑定参考单图")

                    assets_by_id = {a["id"]: a for a in state.get("assets") or []}
                    assets_map: dict[str, dict[str, Any]] = {}
                    inputs_bytes: dict[str, bytes] = {}
                    refs: list[dict[str, str]] = []
                    for idx, b in enumerate(bindings, 1):
                        src_a = assets_by_id.get(b["assetId"])
                        if not src_a and b.get("sha256"):
                            src_a = {"id":b["assetId"]}
                        if not src_a:
                            raise ValueError(f"未找到绑定素材 {b['assetId']}")
                        if b.get("sha256") and b.get("imagePath"):
                            src_a = dict(src_a,boundImagePath=b["imagePath"])
                        raw, fname, sha = self._resolve_asset_image_bytes(src_a)
                        aid = f"{src_a['id']}_{idx}"
                        assets_map[aid] = {"id": aid, "name": fname, "kind": "image", "sha256": sha}
                        inputs_bytes[aid] = raw
                        refs.append({"assetId": aid, "label": f"图片{idx}"})

                    aspect = snapshot.get("targetAspect") or self._target_aspect(state)
                    dur_int = max(5, min(15, int(round(float(seg.get("duration") or 10.0)))))
                    seg_payload = {
                        "id": segment_id,
                        "prompt": str(p_entry.get("promptText") or "").strip(),
                        "params": {
                            "ratio": aspect,
                            "duration": dur_int,
                            "audio": True,
                            "instanceType": account.get("instance") or "default",
                        },
                        "refs": refs,
                    }

                def _save_trial() -> None:
                    write_atomic(receipt_path, canonical(trial))

                with httpx.Client(timeout=120) as client:
                    hub = RunningHub(client, account["site"], account["key"])
                    if not trial.get("taskId") and trial.get("submitting"):
                        raise ValueError("云端可能已接单，请核对任务号，不会重复提交")
                    if not trial.get("taskId"):
                        # An upload can stop before submit. Save its owner with the first handle.
                        trial.update(account=account["name"], workflowId=workflow_id, site=account["site"],
                                     keyFingerprint=hashlib.sha256(account["key"].encode()).hexdigest()[:16])
                        _patch_video({"status": "uploading", "statusText": "正在上传参考单图至 RunningHub…", "error": ""})
                        graph = hub.graph(workflow_id)
                        total_imgs = len(assets_map)
                        done_imgs = len([k for k in assets_map if k in trial["files"]])
                        for aid, a_meta in assets_map.items():
                            if aid in trial["files"]:
                                continue
                            # Upload with automatic retry (up to 3 attempts, keeping already uploaded files)
                            last_err = None
                            for attempt in range(1, 4):
                                try:
                                    _patch_video({
                                        "status": "uploading",
                                        "statusText": f"正在上传参考单图（{done_imgs + 1}/{total_imgs}）" + (f" · 第 {attempt} 次尝试" if attempt > 1 else ""),
                                        "retryCount": max(0, attempt - 1),
                                    })
                                    trial["files"][aid] = hub.upload(a_meta["name"], inputs_bytes[aid])
                                    _save_trial()
                                    done_imgs += 1
                                    last_err = None
                                    break
                                except (httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                                    last_err = exc
                                    if attempt < 3:
                                        wait_s = 5 * (2 ** (attempt - 1))
                                        _patch_video({
                                            "status": "retrying",
                                            "statusText": f"参考图上传波动，{wait_s}秒后自动重试（第 {attempt}/3 次）",
                                            "retryCount": attempt,
                                        })
                                        time.sleep(wait_s)
                            if last_err is not None:
                                raise ValueError(f"参考图上传失败（已保留已传图片）：{last_err}") from last_err

                        nodes = overrides(graph, seg_payload, assets_map, trial["files"], trial["seed"], probe_empty=True)
                        instance = account.get("instance") or "default"

                        # Submit with automatic capacity cooldown retry (code 415/421)
                        max_cap_retries = 5
                        task_id = None
                        for cap_try in range(1, max_cap_retries + 1):
                            _patch_video({
                                "status": "submitting",
                                "statusText": "正在提交 H3 云端生成任务…" + (f"（第 {cap_try} 次）" if cap_try > 1 else ""),
                                "error": "",
                            })
                            trial["submitting"] = True
                            _save_trial()
                            res = hub.submit(workflow_id, nodes, instance)
                            reply = res.get("data") or {}
                            tid = reply.get("taskId") if isinstance(reply, dict) else None
                            code_str = str(res.get("code") or "")
                            if tid:
                                task_id = str(tid)
                                break
                            if res.get("code") not in (None, 0, "0"):
                                trial["submitting"] = False
                                _save_trial()
                                if code_str not in ("415", "421"):
                                    write_atomic(run_dir / f"failed-submission-{time.time_ns()}.json",
                                                 canonical(dict(trial, code=code_str)))
                            if code_str in ("415", "421") and cap_try < max_cap_retries:
                                _patch_video({
                                    "status": "retrying",
                                    "statusText": f"云端名额已满，30秒后自动重试（第 {cap_try}/{max_cap_retries} 次）",
                                    "retryCount": cap_try,
                                })
                                time.sleep(30)
                                continue
                            msg = str(res.get("msg") or code_str or "云端未返回任务号").replace(account["key"], "[hidden]")[:300]
                            if code_str == "821":
                                msg = f"账号「{account['name']}」付费积分不足（821），补充积分后可直接重试。"
                            raise ValueError(f"RunningHub 提交失败：{msg}")

                        trial.update(submitting=False, submittedAt=time.time())
                        trial["taskId"] = str(task_id)
                        trial["workflowId"] = workflow_id
                        trial["account"] = account["name"]
                        _save_trial()

                    task_id = str(trial["taskId"])
                    pending = run_dir / "result.partial"
                    result = None
                    last_fetch_err = None
                    for fetch_try in range(1, 4):
                        try:
                            _patch_video({
                                "status": "generating",
                                "statusText": f"H3 云端生成中（任务 {task_id}）" + (f" · 复查第 {fetch_try} 次" if fetch_try > 1 else ""),
                                "taskId": task_id,
                                "account": account["name"],
                                "error": "",
                            })
                            result = fetch_output(hub, task_id, pending, "214", file_type="mp4",
                                                  submitted_at=trial.get("submittedAt"),
                                                  generation_timeout=VIDEO_GENERATION_TIMEOUT)
                            last_fetch_err = None
                            break
                        except (httpx.TransportError, httpx.HTTPStatusError, TimeoutError, ConnectionError) as exc:
                            last_fetch_err = exc
                            if fetch_try < 3:
                                _patch_video({
                                    "status": "retrying",
                                    "statusText": f"取片连接波动，10秒后继续查原任务 {task_id}（不重提）",
                                    "retryCount": fetch_try,
                                })
                                time.sleep(10)
                    if last_fetch_err is not None or result is None:
                        raise ValueError(f"查询/下载任务 {task_id} 中断（点击恢复取片即可，不会重复提交）：{last_fetch_err}")

                    code_str = str(result.get("code"))
                    if code_str != "0":
                        if code_str in ("805", "807"):
                            trial.update(cloudFailed=True, cloudCode=code_str)
                            _save_trial()
                        if code_str == "807":
                            raise ValueError("视频生成已取消（原任务查询返回 807）")
                        raise ValueError(f"H3 云端生成失败（返回码 {code_str}）")

                    probe_out = json.loads(
                        subprocess.check_output(
                            ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(pending)]
                        )
                    )
                    real_dur = float(probe_out.get("format", {}).get("duration") or 0)
                    if not any(t.get("codec_type") == "video" for t in probe_out.get("streams",[])) or not math.isfinite(real_dur) or real_dur <= 0:
                        raise ValueError("下载的视频文件无效")
                    pending.replace(out_mp4)
                    finished_at = time.time()
                    _patch_video({
                        "status": "done",
                        "statusText": "已完成",
                        "videoPath": str(out_mp4),
                        "selectedVersion": version_no,
                        "versionLabel": f"R{version_no:02d}",
                        "duration": round(real_dur, 2),
                        "finishedAt": finished_at,
                        "elapsedSec": round(max(0.0, finished_at - started_at), 1),
                        "error": "",
                        "updatedAt": _now(),
                    })
            except GenerationTimedOut as exc:
                from .cloudtask import timing
                clock = timing(run_dir)
                clock.update(endedAt=exc.deadline, generationStatus="timed_out", nextCheck=0, failures=0, retryMessage="")
                write_atomic(run_dir / "cloud-task.json", canonical(clock))
                _patch_video({"status": "error", "statusText": VIDEO_WAIT_MESSAGE, "error": VIDEO_WAIT_MESSAGE,
                              "finishedAt": exc.deadline, "elapsedSec": round(max(0, exc.deadline - started_at), 1),
                              "updatedAt": _now()})
            except Exception as exc:
                finished_at = time.time()
                _patch_video({
                    "status": "error",
                    "statusText": "生成失败（可点重试/恢复）",
                    "finishedAt": finished_at,
                    "elapsedSec": round(max(0.0, finished_at - started_at), 1),
                    "error": str(exc)[:300],
                    "updatedAt": _now(),
                })

    def generate_segment_video(self, session_id: str, segment_id: str, *, dry_run: bool = False, resume_same_version: bool = False, comparison_version=None, suggested_prompt=None, expected=None) -> dict[str, Any]:
        import threading

        with self._get_state_lock():
            state = self.load(session_id)
            seg = next((s for s in state["segments"] if s["id"] == segment_id), None)
            if not seg:
                raise Rejected(f"未找到分段 {segment_id}")
            sdir = self._dir(session_id)
            vdir = sdir / "generated_videos"
            vdir.mkdir(exist_ok=True)
            prev = state["videos"].get(segment_id) or {}
            if resume_same_version and prev.get("status") == "done":
                return state
            if expected is not None and expected != prev.get("retryToken", "running"):
                return state
            # A queued/uploading status can outlive the process. Only a live worker
            # blocks another click. The per-version file lock also covers other processes.
            worker_key = (session_id, segment_id)
            if worker_key in self._video_workers:
                return state
            if comparison_version is not None:
                choice = f"{segment_id}:{comparison_version}"
                if choice in state.get("appliedComparisons", {}):
                    return state
                comparison_dir = remake_compare.run_dir(self,session_id,segment_id,comparison_version)
                report_file = comparison_dir/"comparison.json"
                report = remake_compare.read(report_file) if report_file.is_file() else {}
                if report.get("status") not in ("ready","kept") or not report.get("suggestion"):
                    raise Rejected("这一版没有可采用的修改建议")
                if prev.get("selectedVersion") != comparison_version:
                    raise Rejected("已切换视频版本，请查看当前版本的建议")
                snapshot = remake_compare.read(comparison_dir/"input.json")
                from .officialh3 import set_audio
                prompt = set_audio((suggested_prompt or report["suggestion"]).strip(), {"bgm":False},False)
                corrected = self._bind_prompt(state, snapshot["prompt"], prompt)
                if not corrected["validation"]["ok"]:
                    raise Rejected("；".join(corrected["validation"]["errors"]))
                state["prompts"][segment_id] = corrected
            if not resume_same_version and prev.get("status") in ("queued", "uploading", "submitting", "generating", "retrying"):
                return state

            version_no = max(1, int(prev.get("version", 1))) if (resume_same_version and prev) else max(
                int(prev.get("version", 0)) + 1,
                max((int(x["version"]) for x in (prev.get("versions") or [])), default=0) + 1,
            )
            original = {}
            if resume_same_version and not dry_run:
                trial_path = remake_compare.run_dir(self, session_id, segment_id, version_no) / "trial.json"
                if trial_path.is_file():
                    original = json.loads(trial_path.read_bytes())
                if original.get("submitting") and not original.get("taskId"):
                    raise Rejected("云端可能已接单，请先核对任务号，不会重复提交")
                if (prev.get("taskId") and not original.get("taskId")
                        and prev["taskId"] != original.get("resubmittingFrom")):
                    raise Rejected("缺少原任务回执，不能重新提交")
            resubmit = bool(original.get("cloudFailed") and original.get("taskId"))
            if resubmit and (prev.get("status") != "error" or original["taskId"] != prev.get("taskId")):
                prev.update(status="error", taskId=original["taskId"], error="原任务已失败或取消，请手动重新生成本段")
                return self.save(state)
            pinned = (original.get("account") or prev.get("account")) if original.get("taskId") and not resubmit else None
            source = dict(state, models=dict(state.get("models") or {}, videoChannel=pinned)) if pinned else state
            account, workflow_id = (None, "") if dry_run else self._resolve_runninghub_account(source)
            if resume_same_version:
                workflow_id = original.get("workflowId") or prev.get("workflowId") or workflow_id
            if original.get("taskId") and not resubmit:
                if not account or (pinned and account["name"] != pinned):
                    raise Rejected("原任务所属的 RunningHub 账号不可用，请检查账号设置")
                fingerprint = original.get("keyFingerprint")
                if fingerprint and fingerprint != hashlib.sha256(account["key"].encode()).hexdigest()[:16]:
                    from .videoqueue import VideoQueue
                    previous_key = VideoQueue(self.data_root).key({"fingerprint":fingerprint})
                    if not previous_key:
                        raise Rejected("原任务所属的 RunningHub 密钥不可用，保留原任务等待恢复")
                    account = dict(account, key=previous_key)
                if original.get("site") in ("https://www.runninghub.ai", "https://www.runninghub.cn"):
                    account = dict(account, site=original["site"])
            if resume_same_version and not account and not dry_run:
                raise Rejected("当前 RunningHub 账号未配置或密钥不可用，保留原任务")
            if resubmit:
                stamp = hashlib.sha256(canonical(original)).hexdigest()[:16]
                archive = trial_path.with_name(f"failed-submission-{stamp}.json")
                if not archive.exists():
                    write_atomic(archive, canonical(original))
                original["resubmittingFrom"] = original.pop("taskId")
                original.pop("cloudFailed")
                original.pop("cloudCode", None)
                original.pop("submittedAt", None)
            if original and not original.get("taskId") and account:
                fingerprint = hashlib.sha256(account["key"].encode()).hexdigest()[:16]
                owner = original.get("account") or prev.get("account")
                changed = (original.get("keyFingerprint", fingerprint) != fingerprint
                           or (owner and owner != account["name"])
                           or original.get("site", account["site"]) != account["site"])
                if changed:
                    original.update(files={}, account=account["name"], site=account["site"], keyFingerprint=fingerprint)
                if resubmit or changed:
                    write_atomic(trial_path, canonical(original))

            if comparison_version is not None:
                if account is None:
                    raise Rejected("未配置视频生成连接，已保留建议稿")
                state.setdefault("appliedComparisons", {})[choice] = version_no
            if account is not None:
                run = remake_compare.run_dir(self,session_id,segment_id,version_no)
                run.mkdir(parents=True,exist_ok=True)
                if not (run/"input.json").exists() and not (resume_same_version and (prev.get("taskId") or (run/"trial.json").exists())):
                    entry = state.get("prompts",{}).get(segment_id)
                    if not entry:
                        raise Rejected("该段缺少视频提示词")
                    # Bind mutable card images once so resuming or accepting advice uses this version's references.
                    frozen = []
                    for binding in entry.get("bindings",[]):
                        card = next((a for a in state["assets"] if a["id"]==binding["assetId"]),{})
                        raw, name, sha = self._resolve_asset_image_bytes(dict(card,
                            boundImagePath=binding.get("imagePath") or card.get("boundImagePath",""),
                            boundImageUrl=binding.get("imageUrl") or card.get("boundImageUrl","")))
                        ref = sdir/"video_references"/(sha+Path(name).suffix)
                        if not ref.is_file():
                            ref.parent.mkdir(exist_ok=True)
                            write_atomic(ref,raw)
                        frozen.append(dict(binding,imagePath=str(ref),sha256=sha))
                    prepared = self._bind_prompt(state, dict(entry, bindings=frozen), entry["promptText"])
                    remake_compare.record(run/"input.json",dict(segment=seg,prompt=prepared,
                        targetAspect=self._target_aspect(state),
                        instructions=state.get("initialInstructions","")))
            if account is None:
                out_path = vdir / f"{segment_id}_R{version_no:02d}.mp4"
                clip_src = Path(seg.get("clipPath") or state["video"]["path"])
                if clip_src.is_file():
                    shutil.copy2(clip_src, out_path)
                now_ts = time.time()
                state["videos"][segment_id] = {
                    "segmentId": segment_id,
                    "status": "done",
                    "statusText": "本地演示完成（未配置 RunningHub Key）",
                    "version": version_no,
                    "versionLabel": f"R{version_no:02d}",
                    "videoPath": str(out_path),
                    "duration": seg["duration"],
                    "channel": "local-fallback",
                    "startedAt": now_ts,
                    "finishedAt": now_ts,
                    "elapsedSec": 0.1,
                    "retryCount": 0,
                    "updatedAt": _now(),
                }
                state["step"] = max(state.get("step", 4), 4)
                return self.save(state)

            now_ts = time.time()
            active_task = original.get("taskId") or ""
            started_at = float(prev.get("startedAt") or now_ts) if active_task else now_ts
            state["videos"][segment_id] = {
                "segmentId": segment_id,
                "status": "queued",
                "statusText": f"恢复查询原任务（{account['name']}）" if active_task else f"排队等待中（{account['name']}）",
                "version": version_no,
                "versionLabel": f"R{version_no:02d}",
                "videoPath": "",
                "duration": seg["duration"],
                "channel": account["name"],
                "account": account["name"],
                "workflowId": workflow_id,
                "taskId": active_task,
                "startedAt": started_at,
                "finishedAt": None,
                "elapsedSec": 0.0,
                "retryCount": int(prev.get("retryCount", 0)) + 1 if resume_same_version else 0,
                "error": "",
                "updatedAt": _now(),
            }
            state["step"] = max(state.get("step", 4), 4)
            saved = self.save(state)
            self._video_workers.add(worker_key)

        def run(*args):
            try:
                self._run_h3_segment_worker(*args)
            finally:
                with self._get_state_lock():
                    self._video_workers.discard(worker_key)

        try:
            threading.Thread(target=run, args=(session_id, segment_id, version_no, account, workflow_id),
                             daemon=True).start()
        except Exception:
            with self._get_state_lock():
                self._video_workers.discard(worker_key)
            raise
        return saved

    def retry_segment_video(self, session_id: str, segment_id: str, *, expected=None) -> dict[str, Any]:
        """Safely retry or resume a failed/interrupted segment without double-submitting an existing RunningHub taskId."""
        return self.generate_segment_video(session_id, segment_id, resume_same_version=True, expected=expected)

    def recover_inflight_media(self) -> list[dict[str, str]]:
        """On server startup, resume polling already-accepted RunningHub video/BGM tasks without resubmitting."""
        resumed: list[dict[str, str]] = []
        if not self.root.is_dir():
            return resumed
        for state_file in sorted(self.root.glob("*/state.json")):
            session_id = state_file.parent.name
            try:
                state = self.load(session_id)
            except Exception:
                continue
            for sid, v in (state.get("videos") or {}).items():
                if not isinstance(v, dict):
                    continue
                task_id = str(v.get("taskId") or "").strip()
                if not task_id and v.get("status") == "submitting":
                    trial = remake_compare.run_dir(self, session_id, sid, int(v.get("version", 1))) / "trial.json"
                    if trial.is_file():
                        task_id = str(json.loads(trial.read_bytes()).get("taskId") or "")
                if task_id and v.get("status") in ("generating", "queued", "retrying", "submitting"):
                    try:
                        result = self.retry_segment_video(session_id, sid)
                        if result and result["videos"][sid].get("status") == "error":
                            continue  # A terminal receipt arrived before the last status was saved.
                        resumed.append({"sessionId": session_id, "kind": "video", "segmentId": sid, "taskId": task_id})
                    except Exception:
                        continue
            bgm = state.get("bgm") or {}
            bgm_task = str(bgm.get("taskId") or "").strip() if isinstance(bgm, dict) else ""
            if bgm.get("channel")=="sound" and bgm.get("status") in ("queued","submitting","generating"):
                try:
                    self.generate_bgm(session_id, resume=True)
                    resumed.append({"sessionId":session_id, "kind":"bgm", "segmentId":"bgm"})
                except Rejected:
                    continue
            elif bgm_task and bgm.get("status") in ("generating", "queued", "retrying"):
                try:
                    self.generate_bgm(session_id, resume=True)
                    resumed.append({"sessionId": session_id, "kind": "bgm", "segmentId": "bgm", "taskId": bgm_task})
                except Exception:
                    continue
        return resumed

    def select_segment_video_version(self, session_id: str, segment_id: str, version_no: int) -> dict[str, Any]:
        """Select any historical generated version (R01, R02, ...) as the active clip for preview & Step 5 finecut."""
        with self._get_state_lock():
            state = self.load(session_id)
            v = (state.get("videos") or {}).get(segment_id)
            if not v:
                raise Rejected(f"未找到分段 {segment_id} 的视频记录")
            target_mp4 = self._dir(session_id) / "generated_videos" / f"{segment_id}_R{int(version_no):02d}.mp4"
            if not target_mp4.is_file():
                raise Rejected(f"分段 {segment_id} 的历史版本 R{int(version_no):02d} 不存在")
            try:
                dur = probe_video(target_mp4)["duration"]
            except Exception:
                dur = float(v.get("duration") or 10.0)
            v["selectedVersion"] = int(version_no)
            v["versionLabel"] = f"R{int(version_no):02d}"
            v["videoPath"] = str(target_mp4)
            v["duration"] = round(dur, 2)
            if v.get("status") == "error":
                v["status"] = "done"
                v["statusText"] = f"已切换采用 R{int(version_no):02d}"
            return self.save(state)

    def generate_all_videos(self, session_id: str) -> dict[str, Any]:
        """Start RunningHub H3 generation for all segments that are not yet done or currently running (respecting account capacity)."""
        state = self.load(session_id)
        for seg in state["segments"]:
            cur = (state.get("videos") or {}).get(seg["id"]) or {}
            if cur.get("status") in ("done", "queued", "uploading", "submitting", "generating", "retrying"):
                continue
            if cur.get("status") == "error":
                state = self.retry_segment_video(session_id, seg["id"])
            else:
                state = self.generate_segment_video(session_id, seg["id"])
        return state

    def strip_all_prompts_bgm(self, session_id: str) -> dict[str, Any]:
        """Set non_diegetic_music to N/A across every segment prompt without re-running LLM."""
        from . import officialh3
        state = self.load(session_id)
        for sid, entry in (state.get("prompts") or {}).items():
            txt = str(entry.get("promptText") or "")
            if txt:
                new_txt = officialh3.set_audio(txt, {"bgm": False}, False)
                entry["promptText"] = new_txt
                entry["validation"] = validate_ref2va_prompt(new_txt, len(entry.get("bindings") or []))
        return self.save(state)

    # ---------- Optional Standalone BGM Generation (Suno via RunningHub — NEVER auto-generated, director decides) ----------
    def _resolve_runninghub_suno(self, state: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        from .videoqueue import VideoQueue
        from . import onlineworkflows
        account, _ = self._resolve_runninghub_account(state)
        vq = VideoQueue(self.data_root)
        with vq.db() as db:
            wf_row = db.execute("SELECT workflow FROM online_workflow WHERE kind='suno'").fetchone()
            workflow_id = wf_row[0] if wf_row else onlineworkflows.DEFAULTS["suno"]
        return account, workflow_id

    def update_bgm(self, session_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        state = self.load(session_id)
        bgm = state.setdefault("bgm", {
            "status": "idle",
            "prompt": "",
            "exclude": "vocals, singing, lyrics, spoken word",
            "audioPath": "",
            "useInFinecut": False,
            "gainDb": -14,
        })
        for key in ("prompt", "exclude", "useInFinecut", "gainDb"):
            if key in patch:
                bgm[key] = patch[key]
        return self.save(state)

    def _run_suno_bgm_worker(self, session_id: str, account: dict[str, Any], workflow_id: str) -> None:
        import secrets
        import httpx
        from .h3online import RunningHub
        from .cloudtask import fetch_output
        from . import productionmusic

        sdir = self._dir(session_id)
        bgm_dir = sdir / "bgm"
        bgm_dir.mkdir(exist_ok=True)
        receipt_path = bgm_dir / "bgm_trial.json"
        sem = self._get_account_sem(account)

        def _patch_bgm(patch: dict[str, Any]) -> None:
            with self._get_state_lock():
                st = self.load(session_id)
                cur = st.setdefault("bgm", {})
                cur.update(patch)
                self.save(st)

        started_at = time.time()
        with self._get_state_lock():
            st0 = self.load(session_id)
            b0 = st0.get("bgm") or {}
            if b0.get("startedAt"):
                started_at = float(b0["startedAt"])
            style_prompt = str(b0.get("prompt") or "").strip()
            exclude = str(b0.get("exclude") or "vocals, singing, lyrics, spoken word").strip()

        with sem:
            try:
                trial = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.is_file() else {"seed": secrets.randbelow(2**31)}
                if trial.get("cloudFailed"):
                    trial.pop("taskId", None)
                    trial.pop("cloudFailed", None)

                def _save_trial() -> None:
                    write_atomic(receipt_path, canonical(trial))

                with httpx.Client(timeout=120) as client:
                    hub = RunningHub(client, account["site"], account["key"])
                    if not trial.get("taskId"):
                        _patch_bgm({"status": "submitting", "statusText": "正在提交 Suno 独立配乐任务…", "error": ""})
                        graph = hub.graph(workflow_id)
                        nodes = productionmusic.nodes(graph, {"style": style_prompt, "exclude": exclude, "seed": trial["seed"]})
                        instance = account.get("instance") or "default"
                        task_id = None
                        for cap_try in range(1, 6):
                            res = hub.submit(workflow_id, nodes, instance)
                            reply = res.get("data") or {}
                            tid = reply.get("taskId") if isinstance(reply, dict) else None
                            code_str = str(res.get("code") or "")
                            if tid:
                                task_id = str(tid)
                                break
                            if code_str in ("415", "421") and cap_try < 5:
                                _patch_bgm({"status": "retrying", "statusText": f"云端名额已满，30秒后自动重试（第 {cap_try}/5 次）", "retryCount": cap_try})
                                time.sleep(30)
                                continue
                            msg = str(res.get("msg") or code_str or "云端未返回任务号").replace(account["key"], "[hidden]")[:300]
                            raise ValueError(f"Suno 提交失败：{msg}")
                        trial["taskId"] = str(task_id)
                        trial["workflowId"] = workflow_id
                        trial["account"] = account["name"]
                        _save_trial()

                    task_id = str(trial["taskId"])
                    pending = bgm_dir / "soundtrack.partial"
                    result = None
                    last_err = None
                    for fetch_try in range(1, 4):
                        try:
                            _patch_bgm({"status": "generating", "statusText": f"Suno 配乐生成中（任务 {task_id}）", "taskId": task_id, "account": account["name"], "error": ""})
                            result = fetch_output(hub, task_id, pending, "49")
                            last_err = None
                            break
                        except (httpx.TransportError, httpx.HTTPStatusError, TimeoutError, ConnectionError) as exc:
                            last_err = exc
                            if fetch_try < 3:
                                _patch_bgm({"status": "retrying", "statusText": f"取回配乐波动，10秒后续查任务 {task_id}（不重提）", "retryCount": fetch_try})
                                time.sleep(10)
                    if last_err is not None or result is None:
                        raise ValueError(f"取回配乐任务 {task_id} 中断（点恢复即可，不会重提）：{last_err}")

                    code_str = str(result.get("code"))
                    if code_str != "0":
                        if code_str == "805":
                            trial["cloudFailed"] = True
                            _save_trial()
                        raise ValueError(f"Suno 配乐生成失败（返回码 {code_str}）")

                    # Convert/normalize to clean MP3 for universal browser playback & FFmpeg finecut mixing
                    out_mp3 = bgm_dir / "bgm.mp3"
                    subprocess.run(
                        ["ffmpeg", "-v", "error", "-y", "-i", str(pending), "-c:a", "libmp3lame", "-q:a", "2", str(out_mp3)],
                        check=True,
                    )
                    pending.unlink(missing_ok=True)
                    finished_at = time.time()
                    _patch_bgm({
                        "status": "done",
                        "statusText": "独立 BGM 已生成（默认不自动混入，您可在下方勾选）",
                        "audioPath": str(out_mp3),
                        "finishedAt": finished_at,
                        "elapsedSec": round(max(0.0, finished_at - started_at), 1),
                        "error": "",
                        "updatedAt": _now(),
                    })
            except Exception as exc:
                finished_at = time.time()
                _patch_bgm({
                    "status": "error",
                    "statusText": "配乐生成失败（可点重试/恢复）",
                    "finishedAt": finished_at,
                    "elapsedSec": round(max(0.0, finished_at - started_at), 1),
                    "error": str(exc)[:300],
                    "updatedAt": _now(),
                })

    def _sound_worker(self, sid, job):
        from . import codexsound
        folder = self._dir(sid) / "bgm" / job["take"]
        def patch(**values):
            with self._get_state_lock():
                state = self.load(sid)
                if state["bgm"].get("take") == job["take"]:
                    state["bgm"].update(values)
                    self.save(state)
        def record(receipt):
            patch(status="generating", statusText="GPT Sound 正在处理配乐",
                  canRecover=bool(receipt.get("task")), submitted=receipt["submitted"])
        try:
            path = codexsound.render(folder, job["spec"], record, attempted=job.get("submitted",False))
            patch(status="done", audioPath=str(path), error="", statusText="独立 BGM 已生成",
                  finishedAt=time.time(), elapsedSec=round(time.time()-job["startedAt"],1))
        except Exception as exc:
            error = str(exc) if isinstance(exc, codexsound.SoundError) else "GPT Sound 未完成配乐，已保留原任务。"
            patch(status="error", error=error, statusText=error, terminal=isinstance(exc,codexsound.Terminal),
                  elapsedSec=round(time.time()-job["startedAt"],1))
        finally:
            with self._get_state_lock():
                self._sound_workers.discard(sid)

    def generate_bgm(self, session_id: str, *, prompt: str = "", exclude: str = "", resume: bool = False,
                     channel: str = "default") -> dict[str, Any]:
        """Only the director starts a new take. Recovery keeps its original channel and inputs."""
        import threading

        with self._get_state_lock():
            state = self.load(session_id)
            prev = state.get("bgm") or {}
            if session_id in self._sound_workers:
                return state
            if resume:
                channel = prev.get("channel", "suno")
            elif channel == "default":
                owner = getattr(self.wb, "parent", self.wb)
                channel = owner.get_setting("music-channel","suno") if hasattr(owner,"get_setting") else "suno"
            if channel not in ("sound","suno"):
                raise Rejected("请选择配乐通道")
            if not resume and prev.get("channel")=="sound" and prev.get("status")=="error" and prev.get("submitted") and not prev.get("terminal"):
                raise Rejected("请先核对原配乐任务，未重复生成")
            if not resume and prev.get("status") in ("queued", "submitting", "generating", "retrying"):
                return state
            default_prompt = (
                "Lighthearted playful acoustic pizzicato strings, warm marimba, bouncy ukulele rhythm, "
                "bright comedic pet video underscore, clean instrumental, cheerful upbeat tempo."
            )
            style_prompt = prompt.strip() or str(prev.get("prompt") or "").strip() or default_prompt
            excl = exclude.strip() or str(prev.get("exclude") or "vocals, singing, lyrics, spoken word").strip()
            if channel=="sound":
                from . import codexsound
                if resume:
                    if prev.get("terminal") or prev.get("status")=="done" or not prev.get("take"):
                        raise Rejected("当前没有可恢复的 GPT Sound 任务")
                    job = dict(prev, status="queued", statusText="正在核对原配乐任务", error="")
                else:
                    timeline = self._compute_final_timeline(state)
                    total = timeline[-1]["t1"] if timeline else (state.get("video") or {}).get("duration",0)
                    try:
                        seconds = codexsound.duration(total)
                    except ValueError as exc:
                        raise Rejected(str(exc)) from exc
                    job = dict(channel="sound", take=uuid.uuid4().hex, status="queued", statusText="GPT Sound 排队中",
                               prompt=style_prompt, exclude=excl, useInFinecut=False, gainDb=prev.get("gainDb",-14),
                               startedAt=time.time(), spec=dict(seconds=seconds, style=style_prompt, exclude=excl,
                                                              seed=uuid.uuid4().int % (2**31)))
                state["bgm"] = job
                saved = self.save(state)
                self._sound_workers.add(session_id)
                threading.Thread(target=self._sound_worker, args=(session_id,job), daemon=True).start()
                return saved
            account, workflow_id = self._resolve_runninghub_suno(state)
            if account is None:
                raise Rejected("未配置可用的 RunningHub Key，无法调用 Suno 生成独立 BGM")

            receipt_path = self._dir(session_id) / "bgm" / "bgm_trial.json"
            if not resume and receipt_path.is_file():
                receipt_path.unlink(missing_ok=True)

            now_ts = time.time()
            state["bgm"] = {
                "channel": "suno",
                "status": "queued",
                "statusText": f"恢复查询原配乐任务（{account['name']}）" if (resume and prev.get("taskId")) else f"独立 BGM 排队中（{account['name']}）",
                "prompt": style_prompt,
                "exclude": excl,
                "audioPath": prev.get("audioPath", "") if resume else "",
                "useInFinecut": bool(prev.get("useInFinecut", False)),
                "gainDb": prev.get("gainDb", -14),
                "account": account["name"],
                "workflowId": workflow_id,
                "taskId": prev.get("taskId", "") if resume else "",
                "startedAt": float(prev.get("startedAt") or now_ts) if (resume and prev.get("taskId")) else now_ts,
                "finishedAt": None,
                "elapsedSec": 0.0,
                "retryCount": int(prev.get("retryCount", 0)) + 1 if resume else 0,
                "error": "",
                "updatedAt": _now(),
            }
            saved = self.save(state)
        t = threading.Thread(
            target=self._run_suno_bgm_worker,
            args=(session_id, account, workflow_id),
            daemon=True,
        )
        t.start()
        return saved

    # ---------- Step 5: Story-Driven Auto Captions + Fine Cut + Unified 4-Platform Publishing Copy ----------
    def _compute_final_timeline(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Compute exact cumulative [t0, t1] ranges for each segment in the concatenated cut."""
        timeline = []
        cursor = 0.0
        for seg in state.get("segments") or []:
            sid = seg["id"]
            v = (state.get("videos") or {}).get(sid) or {}
            p = Path(v["videoPath"]) if (v.get("videoPath") and Path(v["videoPath"]).is_file()) else Path(seg.get("clipPath") or "")
            dur = float(v.get("duration") or seg.get("duration") or 5.0)
            if p.is_file():
                try:
                    dur = probe_video(p)["duration"]
                except Exception:
                    pass
            ptxt = str((state.get("prompts") or {}).get(sid, {}).get("promptText") or "")
            m = re.search(r"summary\s*:\s*\n(.+?)(?:\n\n|\Z)", ptxt, flags=re.S)
            summary = " ".join(m.group(1).split())[:260] if m else seg.get("label", sid)
            timeline.append({
                "segmentId": sid,
                "label": seg.get("label", sid),
                "t0": round(cursor, 2),
                "t1": round(cursor + dur, 2),
                "duration": round(dur, 2),
                "summary": summary,
            })
            cursor += dur
        return timeline

    def _generate_story_captions(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Automatically plan punchy, story-driven brand captions timed to real plot beats across the whole video."""
        timeline = self._compute_final_timeline(state)
        if not timeline:
            return []
        total_dur = timeline[-1]["t1"]
        is_puggy = "puggy" in (state.get("projectName") or "").lower()

        executor, model_name = self._resolve_role(state, "writing")
        if executor is not None:
            from .executors.base import ExecRequest
            workdir = self._dir(state["id"]) / "caption_run"
            workdir.mkdir(parents=True, exist_ok=True)
            tl_text = "\n".join(
                f"- {item['label']} ({item['t0']:.1f}s – {item['t1']:.1f}s): {item['summary']}"
                for item in timeline
            )
            target_count = max(3, min(10, int(round(total_dur / 18.0)) + 2))
            brand_note = (
                "Characters: MILO (chubby orange cat in yellow shirt) and LEO (tabby cat in blue shirt). "
                "Style: PUGGY ROOM signature playful, punchy, witty English reaction/punchline captions "
                "(e.g. 'Wait. What is *MILO* doing?', 'Total *flour* disaster.', 'Not even *sorry*.')."
                if is_puggy else
                "Style: punchy, witty, concise English storytelling reaction/hook captions."
            )
            schema = {
                "type": "object",
                "properties": {
                    "captions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "t0": {"type": "number"},
                                "t1": {"type": "number"},
                                "text": {"type": "string"},
                                "segmentId": {"type": "string"},
                            },
                            "required": ["t0", "t1", "text", "segmentId"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["captions"],
                "additionalProperties": False,
            }
            prompt = (
                "You are a viral short-form video editor designing story-driven on-screen brand captions.\n"
                f"Total video duration: {total_dur:.1f}s\n"
                f"{brand_note}\n\n"
                f"Exact segment timeline and story beats:\n{tl_text}\n\n"
                "RULES:\n"
                f"1. Plan {target_count} punchy English captions placed ONLY at genuine story hooks, comedy turns, reactions, and the ending payoff (do NOT spam captions every second).\n"
                "2. Include 1 opening hook caption near 0.5s–2.8s, key mid-story punchlines aligned to the exact seconds in the timeline above, and 1 warm/funny closing caption near the end.\n"
                "3. Each caption MUST be 2–6 short English words (<= 34 characters), using `*word*` around ONE key emphasis word for the signature yellow highlight pill (e.g. `Watch *MILO* go.`).\n"
                "4. Each caption lasts 1.8s–2.8s, strictly within `[0.3, total_dur - 0.3]`, sorted chronologically with NO overlapping timestamps.\n"
                "5. Pure English only, zero Chinese, zero generic filler like 'A little MILO. Every day.' — every caption MUST react directly to what is happening on screen at that timestamp!"
            )
            try:
                outcome = self._model_call(state, "writing", executor, ExecRequest(
                    run_id="rmk_cap_" + uuid.uuid4().hex[:8],
                    purpose="create",
                    kind="draft",
                    prompt=prompt,
                    schema=schema,
                    session_mode="ephemeral",
                    workdir=workdir,
                    model=model_name,
                    timeout=90,
                ))
                if not outcome.ok:
                    raise Rejected(outcome.diagnostic or "写文字调用失败")
                if isinstance(outcome.structured, dict):
                    raw_caps = outcome.structured.get("captions") or []
                    cleaned = []
                    last_end = 0.0
                    for c in sorted(raw_caps, key=lambda x: float(x.get("t0", 0))):
                        txt = str(c.get("text") or "").strip()
                        if not txt or re.search(r"[\u4e00-\u9fff]", txt):
                            continue
                        t0 = max(last_end + 0.3, min(total_dur - 1.2, float(c.get("t0", 0.5))))
                        t1 = max(t0 + 1.4, min(total_dur - 0.2, float(c.get("t1", t0 + 2.2))))
                        if t1 <= t0 + 0.5:
                            continue
                        cleaned.append({
                            "t0": round(t0, 2),
                            "t1": round(t1, 2),
                            "text": txt,
                            "segmentId": str(c.get("segmentId") or ""),
                        })
                        last_end = t1
                    if cleaned:
                        return cleaned
            except Rejected:
                raise

        raise Rejected("写文字型号未返回有效字幕，保留上一版")

    def generate_auto_captions(self, session_id: str) -> dict[str, Any]:
        state = self.load(session_id)
        caps = self._generate_story_captions(state)
        state["finecut"]["captions"] = caps
        return self.save(state)

    def render_final_cut(
        self,
        session_id: str,
        *,
        caption_style: str = "brand",
        captions: list[dict[str, Any]] | None = None,
        include_brand_outro: bool | None = None,
        auto_captions: bool = False,
    ) -> dict[str, Any]:
        state_path = self._state_path(session_id)
        if not state_path.is_file():
            raise Rejected("未找到该拉片任务")
        fc_dir = state_path.parent / "finecut"
        if fc_dir.resolve() != fc_dir.absolute():
            raise Rejected("拉片精剪目录位置异常")
        fc_dir.mkdir(exist_ok=True)
        with media.exclusive(fc_dir, wait=True):
            return self._render_final_cut(session_id, fc_dir, caption_style, captions, include_brand_outro, auto_captions)

    def _adapted_beats(self, state, clips):
        """Use only the generation inputs of the exact clips going into this cut."""
        if not getattr(self.wb, "db_path", None) or not state.get("projectId"):
            return []
        from .db import connect
        with connect(self.wb.db_path) as db:
            if not db.execute("SELECT 1 FROM project WHERE id=? AND config_id='puggy'",
                              (state["projectId"],)).fetchone():
                return []
        beats = []
        for seg, clip in zip(state["segments"], clips):
            sid = seg["id"]
            video = state["videos"].get(sid) or {}
            number = video.get("selectedVersion")
            if type(number) is not int or video.get("videoPath") != clip:
                return []
            folder = remake_compare.run_dir(self, state["id"], sid, number)
            if Path(clip) != folder.parent / f"{sid}_R{number:02d}.mp4":
                return []
            try:
                prompt = remake_compare.read(folder / "input.json")["prompt"]["promptText"]
                match = re.search(r"(?ms)^\s*summary\s*:\s*(.+?)^\s*retention_analysis\s*:", prompt)
            except (OSError, ValueError, KeyError, TypeError):
                return []
            if not match or not match[1].strip():
                return []
            beats.append(" ".join(match[1].split())[:500])
        return beats if len(beats) == len(state["segments"]) else []

    def _render_final_cut(self, session_id, fc_dir, caption_style, captions, include_brand_outro, auto_captions):
        state = self.load(session_id)

        clip_files = []
        for seg in state["segments"]:
            v = state["videos"].get(seg["id"])
            p = Path(v["videoPath"]) if (v and v.get("videoPath") and Path(v["videoPath"]).is_file()) else Path(seg.get("clipPath") or "")
            if not p.is_file():
                raise Rejected(f"分段 {seg['id']} 尚未生成视频")
            clip_files.append(str(p))

        work = remakefinecut.begin(fc_dir)
        concat_txt = work / "concat.txt"
        concat = "\n".join(f"file '{clip}'" for clip in clip_files) + "\n"
        write_atomic(concat_txt, concat.encode("utf-8"))
        raw_mov = work / "cut_raw.mov"
        with media.generating(raw_mov, work):
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0",
                    "-i", str(concat_txt),
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(raw_mov),
                ],
                check=True,
            )

        # Optional story-driven brand large-font captions via packaged milo-leo-finecut engine
        final_src = raw_mov
        if caption_style in ("off", "none", "disabled"):
            cap_list = []
        elif auto_captions or (captions is None and not state["finecut"].get("captions")):
            cap_list = self._generate_story_captions(state)
        else:
            cap_list = captions if captions is not None else state["finecut"].get("captions", [])

        if caption_style not in ("off", "none", "disabled") and cap_list:
            import sys
            skill_fc = Path(__file__).resolve().parents[2] / "resources/skills/milo-leo-finecut/finecut"
            if str(skill_fc) not in sys.path:
                sys.path.insert(0, str(skill_fc))
            import workbench_run
            from common import set_frame
            info = probe_video(raw_mov)
            set_frame(info["width"], info["height"])

            class _TL:
                total = info["duration"]

            with media.generating(work / "cut_sub.mov", work):
                burned = workbench_run._burn_optional_captions(
                    work,
                    {"captionStyle": caption_style, "captions": cap_list},
                    {"captionStyle": caption_style, "captions": cap_list},
                    _TL,
                )
            final_src = work / burned

        # 1. Optional independent BGM mix (ONLY when director explicitly enabled useInFinecut)
        main_with_audio = final_src
        bgm = state.get("bgm") or {}
        bgm_path = Path(bgm.get("audioPath") or "") if bgm.get("useInFinecut") else None
        mix = None
        if bgm_path and bgm_path.is_file():
            gain_db = float(bgm.get("gainDb", -14))
            main_with_audio = work / "main_mixed.mp4"
            with media.generating(main_with_audio, work):
                subprocess.run(
                    [
                        "ffmpeg", "-v", "error", "-y",
                        "-i", str(final_src),
                        "-stream_loop", "-1", "-i", str(bgm_path),
                        "-filter_complex", f"[1:a]volume={gain_db}dB[bg];[0:a][bg]amix=inputs=2:duration=first:dropout_transition=2[aout]",
                        "-map", "0:v:0", "-map", "[aout]",
                        "-c:v", "copy", "-c:a", "aac", "-ar", "48000", "-ac", "2", "-shortest",
                        str(main_with_audio),
                    ],
                    check=True,
                )
            mix = dict(audioPath=str(bgm_path), gainDb=gain_db)

        # 2. Append packaged PUGGY ROOM brand outro (2s vertical EndSting / 10s 16:9 EndScreen) when enabled
        use_outro = state["finecut"].get("includeBrandOutro", "puggy" in (state.get("projectName") or "").lower()) if include_brand_outro is None else bool(include_brand_outro)
        # Marketing projects strictly forbid brand outro per system rules 3.2
        if "营销" in (state.get("projectName") or ""):
            use_outro = False
        final_mp4 = fc_dir / f"{state['id']}_成片.mp4"
        candidate = main_with_audio
        outro_used_path = ""
        if use_outro:
            outro_dir = Path(__file__).resolve().parents[2] / "resources/skills/milo-leo-finecut/品牌片尾/out"
            main_info = probe_video(main_with_audio)
            mw, mh = main_info["width"], main_info["height"]
            mfps = main_info.get("fps") or 24.0
            import datetime
            products = ("mug", "tee", "tote")
            prod = products[datetime.date.today().isocalendar()[1] % len(products)]
            if mw > mh:
                cand = outro_dir / f"PuggyRoom_EndScreen16x9_{prod}.mp4"
            else:
                cand = outro_dir / f"PuggyRoom_EndSting_{prod}.mp4"
            if not cand.is_file():
                cand = next(iter(sorted(outro_dir.glob("PuggyRoom_EndSting_*.mp4"))), Path(""))
            if cand.is_file():
                outro_used_path = str(cand)
                candidate = work / "with_outro.mp4"
                with media.generating(candidate, work):
                    subprocess.run([
                        "ffmpeg", "-v", "error", "-y",
                        "-i", str(main_with_audio),
                        "-i", str(cand),
                        "-filter_complex",
                        (
                            f"[0:v]fps={mfps:.6g},scale={mw}:{mh}:force_original_aspect_ratio=decrease,"
                            f"pad={mw}:{mh}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1[v0];"
                            f"[1:v]fps={mfps:.6g},scale={mw}:{mh}:force_original_aspect_ratio=decrease,"
                            f"pad={mw}:{mh}:(ow-iw)/2:(oh-ih)/2:color=0xFEF8E8,setsar=1[v1];"
                            "[0:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo[a0];"
                            "[1:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo[a1];"
                            "[v0][a0][v1][a1]concat=n=2:v=1:a=1[vout][aout]"
                        ),
                        "-map", "[vout]", "-map", "[aout]",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2",
                        "-movflags", "+faststart",
                        str(candidate),
                    ], check=True)

        verified = probe_video(candidate)
        if not verified["hasVideo"] or not math.isfinite(verified["duration"]) or verified["duration"] <= 0:
            raise Rejected("拉片精剪成片无法读取，请重新渲染")

        state["finecut"].update({
            "captionStyle": caption_style,
            "captions": cap_list,
            "includeBrandOutro": use_outro,
            "brandOutroFile": Path(outro_used_path).name if outro_used_path else "",
            "outputVideo": str(final_mp4),
            "renderedAt": _now(),
            "renderClips": clip_files,
            "adaptedBeats": self._adapted_beats(state, clip_files),
            "renderSha256": _sha256_file(candidate),
            "renderMix": mix,
            "renderCheck": verified,
        })

        state["step"] = 5
        remakefinecut.record_publication(work, candidate, state["finecut"]["renderedAt"])
        candidate.replace(final_mp4)
        self.save(state)
        return self.regenerate_publish_copy(state["id"])

    def regenerate_publish_copy(self, session_id: str) -> dict[str, Any]:
        state = self.load(session_id)
        try:
            copy = self._build_publish_copy(state)
        except Exception as exc:
            with self._get_state_lock():
                latest = self.load(session_id)
                if latest.get("finecut", {}).get("renderedAt") != state.get("finecut", {}).get("renderedAt"):
                    return latest
                latest["publishCopyError"] = str(exc)[:600]
                return self.save(latest)
        with self._get_state_lock():
            latest = self.load(session_id)
            if latest.get("finecut", {}).get("renderedAt") != state.get("finecut", {}).get("renderedAt"):
                return latest
            clips = [(state["videos"].get(s["id"]) or {}).get("videoPath") or s.get("clipPath")
                     for s in state["segments"]]
            cut = state.get("finecut", {})
            digest = cut.get("renderSha256")
            current = latest.get("finecut", {})
            if current.get("renderSha256") != digest:
                return latest
            card = spcreative.clean(copy.pop("creative", None))
            if card and digest and cut.get("adaptedBeats") and current.get("creativeRender") != digest:
                current.update(creative=card, creativeRender=digest)
            latest["publishCopyRender"] = cut.get("renderedAt") if cut.get("renderClips") == clips else None
            latest["publishCopy"] = copy
            latest.pop("publishCopyError",None)
            return self.save(latest)

    def _build_publish_copy(self, state: dict[str, Any]) -> dict[str, Any]:
        is_puggy = "puggy" in (state.get("projectName") or "").lower()
        target_aspect = self._target_aspect(state)
        is_long_16_9 = target_aspect == "16:9"
        timeline = self._compute_final_timeline(state)
        cut = state.get("finecut") or {}
        beats = cut.get("adaptedBeats") or []
        classify = (bool(beats) and len(beats) == len(timeline) and cut.get("renderSha256")
                    and cut.get("creativeRender") != cut["renderSha256"])
        total_dur = timeline[-1]["t1"] if timeline else float(state["video"].get("duration") or 0)

        def _mmss(sec: float) -> str:
            s = max(0, int(round(sec)))
            return f"{s // 60:02d}:{s % 60:02d}"

        beat_lines = []
        default_chapters = []
        for idx, item in enumerate(timeline):
            ts = _mmss(item["t0"])
            if beats and len(beats) == len(timeline):
                item = dict(item, label=f"Segment {idx + 1}", summary=beats[idx])
            beat_lines.append(f"- {item['label']} ({ts} – {_mmss(item['t1'])}): {item['summary']}")
            if idx == 0 or idx % max(1, len(timeline) // 6) == 0 or idx == len(timeline) - 1:
                short_lbl = item["summary"].split(".")[0][:42].strip() or item["label"]
                default_chapters.append({"at": ts, "label": short_lbl})
        if default_chapters:
            default_chapters[0]["at"] = "00:00"
        story_digest = "\n".join(beat_lines) or f"A {total_dur:.0f}s comedy video featuring the project characters."

        executor, model_name = self._resolve_role(state, "writing")
        if executor is not None and beat_lines:
            from .executors.base import ExecRequest
            workdir = self._dir(state["id"]) / "publish_run"
            workdir.mkdir(parents=True, exist_ok=True)
            brand_guide = (
                "Brand: PUGGY ROOM (MILO = chubby orange cat in yellow T-shirt; LEO = tabby cat in blue T-shirt; optional caring female owner). "
                "Official website CTA to include naturally in every description: https://puggyroom.com. "
                "Tone: warm, funny, punchy, family-friendly pet storytelling — NEVER mention random file hashes or 'remake'."
                if is_puggy else
                f"Brand: {state.get('projectName', 'Studio')}. Tone: engaging, vivid short-form storytelling — NEVER mention random file hashes or 'remake'."
            )
            yt_ts_rule = (
                "   - **MANDATORY 16:9 LONG-VIDEO TIMESTAMPS**: Because this video is 16:9 widescreen (long-form), "
                "the YouTube `description` MUST include a clean YouTube Chapters section starting at `00:00` with 4–7 accurate `MM:SS Short Chapter Title` lines matching the real timeline above, followed by 3–5 `#Hashtags` at the very bottom!\n"
                if is_long_16_9 else
                "   - Because this video is NOT 16:9 (short-form vertical/square), do NOT add chapter timestamps; end the YouTube `description` directly with 3–5 `#Hashtags`.\n"
            )
            schema = {
                "type": "object",
                "properties": {
                    "storyTitle": {"type": "string"},
                    **publishing.four_platform_schema()["properties"],
                },
                "required": ["storyTitle", "youtube", "facebook", "instagram", "tiktok"],
                "additionalProperties": False,
            }
            prompt = (
                "You are an expert English social media director writing native publishing copy STRICTLY matching SocialPublisher's official API constraints for YouTube, Facebook, Instagram, and TikTok.\n\n"
                f"{brand_guide}\n"
                f"Video aspect ratio: {target_aspect} | Total duration: {total_dur:.0f}s\n\n"
                f"Actual segment-by-segment timeline & story beats:\n{story_digest}\n\n"
                "STRICT PLATFORM RULES (SocialPublisher API-enforced):\n"
                "1. **YouTube**:\n"
                "   - `title`: Required, <= 100 characters, NO `<` or `>` characters.\n"
                "   - `description`: <= 5000 UTF-8 bytes, NO `<` or `>`, engaging 3–5 sentence story summary + website CTA + 3–5 `#Hashtags` directly at the end of `description`.\n"
                f"{yt_ts_rule}"
                "   - `tags`: Comma-separated backend SEO tags (<= 480 chars total, pure keywords without `#`, tailored to this story).\n"
                "2. **Facebook**:\n"
                "   - `title`: <= 255 characters (for regular video; Reels ignores title).\n"
                "   - `description`: Pure engaging 2–4 sentence story copy + website CTA (NO `#` hashtags inside description — SocialPublisher appends them automatically).\n"
                "   - `topics`: 3 to 5 BARE topic words separated by spaces WITHOUT `#` (e.g. `PuggyRoom MiloAndLeo FunnyCats CatCooking`).\n"
                "3. **Instagram**:\n"
                "   - NO title field.\n"
                "   - `description` (Caption): Concise 2–3 sentence aesthetic caption with line breaks + website CTA (NO `#` inside caption; total with appended topics <= 2200 chars).\n"
                "   - `topics`: STRICTLY 3 to 5 BARE topic words separated by spaces WITHOUT `#` (IG recommends <= 5 topics to avoid reach throttling).\n"
                "4. **TikTok** (manual publishing):\n"
                "   - `title`: <= 100 chars punchy hook.\n"
                "   - `description`: Snappy 2-sentence caption with engagement question + website CTA.\n"
                "   - `hashtags`: 3 to 5 `#Hashtags` separated by spaces.\n"
                "   - `tags`: 8 to 12 comma-separated keywords.\n"
                "Pure English only. Zero random file IDs."
            )
            try:
                from . import publishintake
                from dataclasses import replace
                card = None
                extra = ("\n仅顶层 creative 用中文，仅按以上改编成片的剧情判断，不放进平台文案。"
                         + spcreative.INSTRUCTION) if classify else ""
                request = ExecRequest(run_id="rmk_pub_" + uuid.uuid4().hex[:8],purpose="create",kind="draft",
                    prompt=prompt + extra,schema=spcreative.model_schema(schema) if classify else schema,
                    session_mode="ephemeral",workdir=workdir,
                    model=model_name,timeout=120,reply_format="fields-v2")
                kept = {}
                for attempt in range(2):
                    outcome = self._model_call(state, "writing", executor, request)
                    if not outcome.ok:
                        raise Rejected(outcome.diagnostic or "写文字调用失败")
                    try:
                        raw = outcome.text if outcome.text is not None else outcome.structured
                        res = publishintake.merge(kept,publishintake.read(raw,remake=True))
                        if classify and isinstance(res, dict) and not attempt:
                            card = spcreative.clean(res.pop("creative", None))
                    except ValueError:
                        res = {}
                    kept,remaining,missing=publishintake.partition(res,schema,{})
                    if not remaining or attempt:
                        break
                    request=replace(request,schema=remaining,prompt=prompt+"\nComplete only these fields: "+
                                    json.dumps(missing)+"\nFrozen copy: "+json.dumps(kept,ensure_ascii=False))
                if isinstance(res, dict):
                    from jsonschema import validate, ValidationError
                    try:
                        validate(res,schema)
                    except ValidationError as exc:
                        raise Rejected("写文字型号返回的发布文案缺少平台字段") from exc
                    if not all(str(res[k]["description"]).strip() for k in ("youtube","facebook","instagram","tiktok")):
                        raise Rejected("写文字型号返回了空白平台文案")
                    platforms = publishing.normalize_four_platform_copy(
                        res,
                        aspect_ratio=target_aspect,
                        chapters=default_chapters,
                        fallback_title=str(res.get("storyTitle") or ""),
                    )
                    yt_title = platforms["youtube"]["title"]
                    return {
                        "storyTitle": str(res.get("storyTitle") or yt_title).strip(),
                        "aspectRatio": target_aspect,
                        "hasYouTubeTimestamps": is_long_16_9,
                        "platforms": platforms,
                        "markdown": publishing.format_unified_platforms_markdown(platforms),
                        "aiWritten": True,
                        **({"creative": card} if card else {}),
                        "updatedAt": _now(),
                    }
            except Rejected:
                raise

        raise Rejected("写文字型号未返回有效发布文案，保留上一版")
