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

import hashlib
import json
import math
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from . import publishing
from .errors import Rejected
from .storage import canonical, write_atomic

MAX_REF_IMAGES = 9
MIN_SEG_SEC = 4.0
MAX_SEG_SEC = 15.0
DEFAULT_SCENE_THRESHOLD = 0.12

PUGGY_FIXED_ROLES = [
    {
        "id": "role_milo",
        "name": "MILO",
        "subtitle": "黄短袖T恤胖橘猫",
        "promptDesc": "MILO, chubby orange cat wearing a yellow short-sleeved T-shirt",
        "vocalRule": "仅喵喵叫，不分配人声编号",
        "noHumanSpeech": True,
    },
    {
        "id": "role_leo",
        "name": "LEO",
        "subtitle": "蓝短袖T恤花猫 · 无白色头带",
        "promptDesc": "LEO, tabby cat wearing a blue short-sleeved T-shirt, without any white headband",
        "vocalRule": "仅喵喵叫，不分配人声编号",
        "noHumanSpeech": True,
    },
    {
        "id": "role_owner",
        "name": "女主人",
        "subtitle": "PUGGY ROOM 独立可选角色",
        "promptDesc": "Female owner in casual warm home attire",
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
    while t < duration - 0.05:
        t_end = min(duration, t + 2.0)
        intervals.append({
            "t0": round(t, 3),
            "t1": round(t_end, 3),
            "tag": f"At 00:{t:06.3f}-00:{t_end:06.3f}:",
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

    def _resolve_vision_executor(self, state: dict[str, Any], pref_key: str = "visionModel") -> tuple[Any | None, str | None]:
        """Resolve user's selected multimodal executor (with graceful fallback to any image-capable executor)."""
        if not self.wb or not getattr(self.wb, "executors", None):
            return None, None
        raw_model = state.get("models", {}).get(pref_key) or state.get("models", {}).get("visionModel") or ""
        provider_name, model_name = None, None
        try:
            parsed = json.loads(raw_model)
            if isinstance(parsed, list) and len(parsed) >= 1:
                provider_name = parsed[0]
                model_name = parsed[1] if len(parsed) > 1 else None
        except Exception:
            pass
        executor = self.wb.executors.get(provider_name) if provider_name else None
        if executor is None:
            from .executors.base import supports_images
            for pname, ex in self.wb.executors.items():
                if supports_images(ex, None):
                    provider_name, executor = pname, ex
                    break
        return executor, model_name

    def _recognize_with_model(
        self,
        state: dict[str, Any],
        frame_paths: list[tuple[str, Path]],
    ) -> dict[str, Any] | None:
        """Call user's selected vision-capable executor across ALL segments (in batches of 8, never skipping any segment)."""
        if not frame_paths:
            return None
        executor, model_name = self._resolve_vision_executor(state, "visionModel")
        if executor is None:
            return None

        # Batch ALL segment frames (up to 8 per batch) so NO segment is ever skipped
        batch_size = 8
        batches = [frame_paths[i : i + batch_size] for i in range(0, len(frame_paths), batch_size)]
        seg_map = {s["id"]: s for s in state["segments"]}

        schema = {
            "type": "object",
            "properties": {
                "storyTheme": {"type": "string"},
                "characters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "origName": {"type": "string"},
                            "visualDesc": {"type": "string"},
                            "segments": {"type": "array", "items": {"type": "string"}},
                            "representativeSegment": {"type": "string"},
                            "suggestedReplaceName": {"type": "string"},
                        },
                        "required": ["origName", "visualDesc", "segments", "representativeSegment", "suggestedReplaceName"],
                        "additionalProperties": False,
                    },
                },
                "scenes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "origName": {"type": "string"},
                            "visualDesc": {"type": "string"},
                            "segments": {"type": "array", "items": {"type": "string"}},
                            "representativeSegment": {"type": "string"},
                        },
                        "required": ["origName", "visualDesc", "segments", "representativeSegment"],
                        "additionalProperties": False,
                    },
                },
                "props": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "origName": {"type": "string"},
                            "visualDesc": {"type": "string"},
                            "diffDesign": {"type": "string"},
                            "segments": {"type": "array", "items": {"type": "string"}},
                            "representativeSegment": {"type": "string"},
                        },
                        "required": ["origName", "visualDesc", "diffDesign", "segments", "representativeSegment"],
                        "additionalProperties": False,
                    },
                },
                "segmentBriefs": {"type": "object"},
            },
            "required": ["storyTheme", "characters", "scenes", "props", "segmentBriefs"],
            "additionalProperties": False,
        }

        from .executors.base import ExecRequest
        workdir = self._dir(state["id"]) / "vision_run"
        workdir.mkdir(exist_ok=True)

        merged_chars: dict[str, dict[str, Any]] = {}
        merged_scenes: dict[str, dict[str, Any]] = {}
        merged_props: dict[str, dict[str, Any]] = {}
        merged_briefs: dict[str, str] = {}
        story_theme = ""
        any_ok = False

        for b_idx, batch in enumerate(batches):
            batch_seg_ids = [sid for sid, _ in batch]
            seg_summary = "\n".join(
                f"- {sid} ({seg_map[sid]['start']:.1f}s–{seg_map[sid]['end']:.1f}s, {seg_map[sid]['duration']:.1f}s)"
                for sid in batch_seg_ids if sid in seg_map
            )
            frame_summary = "\n".join(f"Image {idx + 1}: segment {sid}" for idx, (sid, _) in enumerate(batch))
            known_hint = ""
            if b_idx > 0 and (merged_chars or merged_scenes or merged_props):
                known_hint = (
                    "\n前序批次已识别出的实体名称（如果本批画面中再次出现同一实体，请严格沿用完全一致的 origName 以便合并）：\n"
                    f"- 已有角色：{', '.join(c['origName'] for c in merged_chars.values()) or '无'}\n"
                    f"- 已有场景：{', '.join(s['origName'] for s in merged_scenes.values()) or '无'}\n"
                    f"- 已有道具：{', '.join(p['origName'] for p in merged_props.values()) or '无'}\n"
                )
            prompt = (
                "你是一个专业的拉片拆解助手。请仔细观看按顺序附上的原片代表帧图片，识别出**本批次每一个分段**中真实出现的全部核心角色、主要场景和关键道具。\n"
                f"本批分段列表（共 {len(batch_seg_ids)} 段，必须每一段都覆盖，不得遗漏任何段号）：\n{seg_summary}\n\n"
                f"附带图片对应段号：\n{frame_summary}\n"
                f"{known_hint}\n"
                f"导演初步改造指令：{state.get('initialInstructions') or '无'}\n\n"
                "请严格输出 JSON 对象，包含：\n"
                "0. storyTheme: 用 4–10 个中文字概括本片核心内容作为剧集主题名（如“打枣做枣糕”“猫咪抢零食”，严禁含文件名乱码）\n"
                "1. characters: 数组，每项 {origName, visualDesc, segments (本批中出现的段号数组), representativeSegment, suggestedReplaceName (若导演指令提到替换则填目标名如 MILO/LEO，否则空字符串)}\n"
                "2. scenes: 数组，每项 {origName, visualDesc, segments, representativeSegment}。**重要**：只列真正不同的物理空间地点（全片通常只有 1–3 个主场景，如“户外后院”“室内厨房”）。**严禁**把同一地点里的仰拍蓝天/天空/白云、天花板、地面、墙角或局部特写虚化背景单独拆成新场景——例如仰拍蓝天实质仍在同一户外院子中，必须直接归入对应的户外主场景！\n"
                "3. props: 数组，每项 {origName, visualDesc, diffDesign (必须是**唯一确定**的一个具体外观方案——明确单一颜色、单一材质、单一造型，严禁写“A或B”这种多选描述，确保跨所有分段外观完全一致！), segments, representativeSegment}。只列角色实际手持、使用或关键交互的实体道具，严禁把天空、云朵、阳光、树影、水花、烟尘等自然环境元素列为道具。\n"
                "4. segmentBriefs: 对象，键为本批每个段号，值为该段简要英文画面描述。\n"
                "务必只列画面中真实看到的实体，不要编造画面里不存在的场景或道具，并且确保本批每一个段号都至少匹配到对应的角色或场景！"
            )
            try:
                outcome = executor.start(ExecRequest(
                    run_id=f"rmk_vis_{b_idx}_{uuid.uuid4().hex[:6]}",
                    purpose="create",
                    kind="draft",
                    prompt=prompt,
                    schema=schema,
                    session_mode="ephemeral",
                    workdir=workdir,
                    model=model_name,
                    timeout=180,
                    images=[str(p) for _, p in batch],
                ))
                if not outcome.ok or not isinstance(outcome.structured, dict):
                    continue
                any_ok = True
                res = outcome.structured
                if not story_theme and str(res.get("storyTheme") or "").strip():
                    story_theme = str(res["storyTheme"]).strip()[:20]
                for ch in res.get("characters") or []:
                    key = str(ch.get("origName") or "").strip().lower()
                    if not key:
                        continue
                    if key not in merged_chars:
                        merged_chars[key] = dict(ch)
                    else:
                        merged_chars[key]["segments"] = sorted(set(merged_chars[key].get("segments") or []) | set(ch.get("segments") or []))
                        if not merged_chars[key].get("suggestedReplaceName") and ch.get("suggestedReplaceName"):
                            merged_chars[key]["suggestedReplaceName"] = ch["suggestedReplaceName"]
                for sc in res.get("scenes") or []:
                    key = str(sc.get("origName") or "").strip().lower()
                    if not key:
                        continue
                    if key not in merged_scenes:
                        merged_scenes[key] = dict(sc)
                    else:
                        merged_scenes[key]["segments"] = sorted(set(merged_scenes[key].get("segments") or []) | set(sc.get("segments") or []))
                for pr in res.get("props") or []:
                    key = str(pr.get("origName") or "").strip().lower()
                    if not key:
                        continue
                    if key not in merged_props:
                        merged_props[key] = dict(pr)
                    else:
                        merged_props[key]["segments"] = sorted(set(merged_props[key].get("segments") or []) | set(pr.get("segments") or []))
                for k, v in (res.get("segmentBriefs") or {}).items():
                    if isinstance(v, str) and v.strip():
                        merged_briefs[k] = v.strip()
            except Exception:
                continue

        if not any_ok:
            return None
        return {
            "storyTheme": story_theme,
            "characters": list(merged_chars.values()),
            "scenes": list(merged_scenes.values()),
            "props": list(merged_props.values()),
            "segmentBriefs": merged_briefs,
        }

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
        # Auto-normalize legacy non-sequential '段 XX' labels (e.g. from pre-fix merges) to clean 01..N order
        for idx, seg in enumerate(state.get("segments") or [], 1):
            seg["order"] = idx
            raw_lbl = str(seg.get("label") or "").strip()
            if not raw_lbl or re.fullmatch(r"段\s*\d+", raw_lbl):
                seg["label"] = f"段 {idx:02d}"
        # Auto-clean legacy ugly random-filename titles (e.g. '拉片 · AQOVV8FbuAky...') to rule-based R01 code
        raw_title = str(state.get("title") or "").strip()
        stripped_name = raw_title.replace("拉片 · ", "").strip()
        if raw_title.startswith("拉片 · ") and re.fullmatch(r"[A-Za-z0-9_\-]{16,}", stripped_name):
            from datetime import datetime
            code = state.get("code") or "R01"
            state["code"] = code
            story_t = str((state.get("publishCopy") or {}).get("storyTitle") or "").strip()
            date_tag = datetime.fromtimestamp(float(state.get("createdAt") or time.time())).strftime("%m%d")
            state["title"] = f"{code} · {story_t[:28]}" if story_t else f"{code} · 拉片 {date_tag}"
        # Populate available historical video versions on disk for every segment (so director can preview & pick any R01/R02/...)
        vdir = self._dir(session_id) / "generated_videos"
        if vdir.is_dir():
            vids = state.setdefault("videos", {})
            for seg in state.get("segments") or []:
                sid = seg["id"]
                found_versions = []
                for mp4 in sorted(vdir.glob(f"{sid}_R*.mp4")):
                    m = re.fullmatch(rf"{re.escape(sid)}_R(\d+)\.mp4", mp4.name)
                    if not m:
                        continue
                    vno = int(m.group(1))
                    found_versions.append({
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
        write_atomic(self._state_path(state["id"]), canonical(state))
        return state

    def list_sessions(self, project_id: str | None = None) -> list[dict[str, Any]]:
        items = []
        for child in sorted(self.root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            sp = child / "state.json"
            if not sp.is_file():
                continue
            try:
                st = self.load(child.name)
            except Exception:
                continue
            if project_id and st.get("projectId") != project_id:
                continue
            items.append({
                "id": st["id"],
                "mode": "remake",
                "title": st.get("title", "未命名拉片"),
                "projectId": st.get("projectId"),
                "projectName": st.get("projectName", "PUGGY ROOM"),
                "step": st.get("step", 1),
                "segmentCount": len(st.get("segments", [])),
                "duration": st.get("video", {}).get("duration", 0),
                "updatedAt": st.get("updatedAt"),
            })
        return items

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
        existing_proj_sessions = self.list_sessions(project_id=project_id)
        next_num = len(existing_proj_sessions) + 1
        code = f"R{next_num:02d}"
        date_tag = datetime.now().strftime("%m%d")
        clean_title = (title or "").strip() or f"{code} · 拉片 {date_tag}"
        state: dict[str, Any] = {
            "id": sid,
            "code": code,
            "mode": "remake",
            "title": clean_title,
            "projectId": project_id,
            "projectName": project_name or "PUGGY ROOM",
            "initialInstructions": initial_instructions.strip(),
            "models": {
                "visionModel": (models or {}).get("visionModel") or "gemini-video",
                "promptModel": (models or {}).get("promptModel") or "default-writer",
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
        return self.save(state)

    # ---------- Step 1: Update cuts manually or re-detect with new threshold ----------
    def update_segments(self, session_id: str, segments: list[dict[str, Any]]) -> dict[str, Any]:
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

    # ---------- Step 1 -> Step 2: Real frame extraction + vision recognition + real project library binding ----------
    def confirm_segments_and_prepare_assets(self, session_id: str) -> dict[str, Any]:
        state = self.load(session_id)
        sdir = self._dir(session_id)
        clips_dir = sdir / "clips"
        frames_dir = sdir / "frames"
        clips_dir.mkdir(exist_ok=True)
        frames_dir.mkdir(exist_ok=True)
        src_path = Path(state["video"]["path"])

        frame_paths: list[tuple[str, Path]] = []
        # Slice real MP4 clips + extract representative mid-frame JPEG for every segment
        for seg in state["segments"]:
            clip_out = clips_dir / f"{seg['id']}.mp4"
            if not clip_out.is_file():
                subprocess.run(
                    [
                        "ffmpeg", "-v", "error", "-y",
                        "-ss", f"{seg['start']:.3f}", "-t", f"{seg['duration']:.3f}",
                        "-i", str(src_path),
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart",
                        str(clip_out),
                    ],
                    check=True,
                )
            seg["clipPath"] = str(clip_out)
            mid_t = seg["start"] + min(seg["duration"] * 0.45, max(0.2, seg["duration"] - 0.1))
            frame_out = frames_dir / f"{seg['id']}.jpg"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y",
                    "-ss", f"{mid_t:.3f}", "-i", str(src_path),
                    "-frames:v", "1", "-q:v", "3", str(frame_out),
                ],
                check=True,
            )
            seg["framePath"] = str(frame_out)
            seg["frameUrl"] = f"/api/remake/sessions/{session_id}/media/frame?segmentId={seg['id']}"
            frame_paths.append((seg["id"], frame_out))

        seg_ids = [s["id"] for s in state["segments"]]
        hints = _parse_initial_instructions(state.get("initialInstructions", ""), seg_ids)
        library = self.list_project_library(state.get("projectId", ""))
        is_puggy = "puggy" in (state.get("projectName") or "").lower()

        def frame_url_for(seg_id: str | None) -> str:
            sid = seg_id if seg_id in seg_ids else (seg_ids[0] if seg_ids else "S01")
            return f"/api/remake/sessions/{session_id}/media/frame?segmentId={sid}"

        # Call user's selected vision model to recognize real characters, scenes & props from extracted frames
        recognized = self._recognize_with_model(state, frame_paths)
        seg_briefs = (recognized or {}).get("segmentBriefs") or {}
        if recognized and str(recognized.get("storyTheme") or "").strip():
            theme = str(recognized["storyTheme"]).strip()[:20]
            code = state.get("code") or "R01"
            state["code"] = code
            # Upgrade default date placeholder title to rule-based 'R01 · 剧情主题'
            if re.match(r"^R\d+\s*·\s*拉片", str(state.get("title") or "")) or str(state.get("title") or "").startswith("拉片 · "):
                state["title"] = f"{code} · {theme}"

        # Silent background 2-second breakdown per segment
        bg_descs = {}
        for seg in state["segments"]:
            intervals = _two_second_intervals(seg["duration"])
            brief = str(seg_briefs.get(seg["id"]) or "").strip()
            lines = [
                f"{iv['tag']} {brief or 'Medium live-action shot; main characters interact naturally with key props and react clearly to the beat.'}"
                for iv in intervals
            ]
            bg_descs[seg["id"]] = {
                "style": "Live-action warm cinematic video, natural lighting, shallow depth of field.",
                "intervals": intervals,
                "lines": lines,
                "soundscape": "Natural ambient sound, physical prop sounds, soft cat meows without human speech.",
                "music": "Light pizzicato acoustic strings at upbeat playful tempo, gentle dynamics.",
            }
        state["backgroundDescriptions"] = bg_descs

        assets: list[dict[str, Any]] = []

        if recognized and (recognized.get("characters") or recognized.get("scenes") or recognized.get("props")):
            for idx, ch in enumerate(recognized.get("characters") or [], 1):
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
                    "origFrameUrl": frame_url_for(rep_seg),
                    "actionMode": "replace" if sug else "keep",
                    "boundAssetName": lib_hit["name"] if lib_hit else sug,
                    "boundAssetNote": role_meta["subtitle"] if role_meta else (lib_hit["usage"] if lib_hit else "未绑定则按原样描述"),
                    "boundImageUrl": lib_hit["imageUrl"] if lib_hit else "",
                    "boundLibraryId": lib_hit["id"] if lib_hit else "",
                    "promptDesc": role_meta["promptDesc"] if role_meta else str(ch.get("visualDesc") or orig),
                    "noHumanSpeech": bool(role_meta and role_meta.get("noHumanSpeech")),
                    "segments": ch_segs,
                    "isAddedRole": False,
                    "addedActionBySegment": {},
                })
            for idx, sc in enumerate(recognized.get("scenes") or [], 1):
                orig = str(sc.get("origName") or f"原片场景 {idx}").strip()
                rep_seg = sc.get("representativeSegment") or (sc.get("segments") or seg_ids)[0]
                sc_segs = [s for s in (sc.get("segments") or seg_ids) if s in seg_ids] or seg_ids
                lib_hit = self._match_library_image(library, [orig, hints.get("sceneNote", "")], category="scene")
                assets.append({
                    "id": f"asset_scene_{idx}",
                    "category": "scene",
                    "title": f"{orig} → {lib_hit['name']}" if lib_hit else f"场景 · {orig}",
                    "origName": orig,
                    "origFrameUrl": frame_url_for(rep_seg),
                    "actionMode": "replace" if lib_hit else "keep",
                    "boundAssetName": lib_hit["name"] if lib_hit else "",
                    "boundAssetNote": "项目资产库自动复用" if lib_hit else "可从项目资产库选图或点击生成单图",
                    "boundImageUrl": lib_hit["imageUrl"] if lib_hit else "",
                    "boundLibraryId": lib_hit["id"] if lib_hit else "",
                    "promptDesc": str(sc.get("visualDesc") or orig),
                    "segments": sc_segs,
                    "isAddedRole": False,
                })
            for idx, pr in enumerate(recognized.get("props") or [], 1):
                orig = str(pr.get("origName") or f"原片道具 {idx}").strip()
                diff = str(pr.get("diffDesign") or f"差异化定制 {orig}").strip()
                rep_seg = pr.get("representativeSegment") or (pr.get("segments") or seg_ids)[0]
                pr_segs = [s for s in (pr.get("segments") or seg_ids) if s in seg_ids] or seg_ids
                lib_hit = self._match_library_image(library, [orig], category="prop")
                assets.append({
                    "id": f"asset_prop_{idx}",
                    "category": "prop",
                    "title": f"道具 · {orig}",
                    "origName": orig,
                    "origFrameUrl": frame_url_for(rep_seg),
                    "actionMode": "replace" if lib_hit else "generate",
                    "boundAssetName": lib_hit["name"] if lib_hit else diff[:24],
                    "boundAssetNote": "项目资产库复用" if lib_hit else f"差异化方案：{diff}",
                    "boundImageUrl": lib_hit["imageUrl"] if lib_hit else "",
                    "boundLibraryId": lib_hit["id"] if lib_hit else "",
                    "promptDesc": f"{diff} ({pr.get('visualDesc') or orig})",
                    "segments": pr_segs,
                    "isAddedRole": False,
                })
        else:
            # Fallback when no vision executor is reachable: still attach real extracted frames + real project library images!
            milo_lib = self._match_library_image(library, ["MILO", "milo"], category="character") if is_puggy else None
            leo_lib = self._match_library_image(library, ["LEO", "leo"], category="character") if is_puggy else None
            scene_lib = self._match_library_image(library, [hints.get("sceneNote") or "客厅", "living"], category="scene") if is_puggy else None
            assets = [
                {
                    "id": "asset_char_1",
                    "category": "character",
                    "title": "白猫 → LEO" if is_puggy else "原片角色 A",
                    "origName": "白猫",
                    "origFrameUrl": frame_url_for(seg_ids[0]),
                    "actionMode": "replace" if (is_puggy or hints["useLeo"]) else "keep",
                    "boundAssetName": (leo_lib["name"] if leo_lib else "LEO") if (is_puggy or hints["useLeo"]) else "",
                    "boundAssetNote": "蓝T花猫 · 无白色头带" if (is_puggy or hints["useLeo"]) else "",
                    "boundImageUrl": leo_lib["imageUrl"] if leo_lib else "",
                    "boundLibraryId": leo_lib["id"] if leo_lib else "",
                    "promptDesc": PUGGY_FIXED_ROLES[1]["promptDesc"] if is_puggy else "Original character A",
                    "noHumanSpeech": is_puggy,
                    "segments": seg_ids,
                    "isAddedRole": False,
                    "addedActionBySegment": {},
                },
                {
                    "id": "asset_char_2",
                    "category": "character",
                    "title": "橘猫 → MILO" if is_puggy else "原片角色 B",
                    "origName": "橘猫",
                    "origFrameUrl": frame_url_for(seg_ids[min(1, len(seg_ids) - 1)]),
                    "actionMode": "replace" if (is_puggy or hints["useMilo"]) else "keep",
                    "boundAssetName": (milo_lib["name"] if milo_lib else "MILO") if (is_puggy or hints["useMilo"]) else "",
                    "boundAssetNote": "黄T胖橘猫" if (is_puggy or hints["useMilo"]) else "",
                    "boundImageUrl": milo_lib["imageUrl"] if milo_lib else "",
                    "boundLibraryId": milo_lib["id"] if milo_lib else "",
                    "promptDesc": PUGGY_FIXED_ROLES[0]["promptDesc"] if is_puggy else "Original character B",
                    "noHumanSpeech": is_puggy,
                    "segments": seg_ids,
                    "isAddedRole": False,
                    "addedActionBySegment": {},
                },
                {
                    "id": "asset_scene_1",
                    "category": "scene",
                    "title": f"主场景 → {scene_lib['name']}" if scene_lib else "原片主场景（待选图/生成）",
                    "origName": "原片主场景",
                    "origFrameUrl": frame_url_for(seg_ids[0]),
                    "actionMode": "replace" if scene_lib else "keep",
                    "boundAssetName": scene_lib["name"] if scene_lib else "",
                    "boundAssetNote": "项目资产库复用" if scene_lib else "点击下方从资产库选图或生成",
                    "boundImageUrl": scene_lib["imageUrl"] if scene_lib else "",
                    "boundLibraryId": scene_lib["id"] if scene_lib else "",
                    "promptDesc": hints["sceneNote"] or "Original scene background adapted for the project",
                    "segments": seg_ids,
                    "isAddedRole": False,
                },
            ]
            prop_notes = hints["propNotes"] or [{"orig": "原片关键道具", "target": "差异化定制单图道具"}]
            for idx, pn in enumerate(prop_notes, 1):
                assets.append({
                    "id": f"asset_prop_{idx}",
                    "category": "prop",
                    "title": f"道具 · {pn['orig']}",
                    "origName": pn["orig"],
                    "origFrameUrl": frame_url_for(seg_ids[0]),
                    "actionMode": "generate",
                    "boundAssetName": pn["target"],
                    "boundAssetNote": "功能相同、颜色/材质/造型明显差异化单图（点下方生成单图）",
                    "boundImageUrl": "",
                    "boundLibraryId": "",
                    "promptDesc": f"Visually distinct {pn['target']} (different color, material, and silhouette from original video)",
                    "segments": seg_ids,
                    "isAddedRole": False,
                })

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
        state["visionRecognized"] = bool(recognized)
        state["step"] = max(state.get("step", 2), 2)
        return self.save(state)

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

    def _run_single_asset_image(self, session_id: str, state_snapshot: dict[str, Any], target: dict[str, Any], custom_prompt: str = "") -> tuple[str, str]:
        if not self.wb or not getattr(self.wb, "image_providers_map", None):
            raise Rejected("当前工作台未配置可用的图像通道")
        provider_key = state_snapshot.get("models", {}).get("imageProvider") or next(iter(self.wb.image_providers_map.keys()))
        provider = self.wb.image_providers_map.get(provider_key) or next(iter(self.wb.image_providers_map.values()))
        prompt = self._build_asset_image_prompt(target, custom_prompt)
        req_id = f"rmk_{session_id}_{target['id']}_{int(time.time() * 1000)}"
        caps = getattr(provider, "capabilities", None) or {}
        avail_sizes = caps.get("sizes") or []
        target_aspect = self._target_aspect(state_snapshot)
        if target.get("category") == "prop" or target_aspect == "1:1":
            size = "1024x1024"
        elif target_aspect in ("16:9", "4:3", "3:2", "21:9"):
            size = "1536x1024"
        else:
            size = "1024x1536"
        if avail_sizes and size not in avail_sizes:
            size = avail_sizes[0]
        avail_models = caps.get("models") or []
        model = avail_models[0] if avail_models else "gpt-image-1"
        outcome = provider.submit({
            "local_request_id": req_id,
            "operation": "generate",
            "model": model,
            "prompt": prompt,
            "size": size,
            "quality": "medium",
            "inputs": [],
        })
        if outcome.state not in ("succeeded", "done") or not getattr(outcome, "data", None):
            raise Rejected(f"生图失败：{getattr(outcome, 'error', None) or outcome.state}")
        adir = self._dir(session_id) / "assets"
        adir.mkdir(exist_ok=True)
        out_png = adir / f"{target['id']}.png"
        out_png.write_bytes(outcome.data)
        url = f"/api/remake/sessions/{session_id}/media/asset?assetId={target['id']}&t={int(time.time())}"
        # Auto-describe the actual generated PNG in 1 concrete English sentence so EVERY segment referencing this prop uses 100% consistent visual wording (no 'A or B' drift!)
        visual_caption = self._caption_generated_asset(state_snapshot, target, out_png)
        if visual_caption:
            target["generatedCaption"] = visual_caption
        return str(out_png), url

    def _caption_generated_asset(self, state: dict[str, Any], target: dict[str, Any], image_path: Path) -> str:
        executor, model_name = self._resolve_vision_executor(state, "visionModel")
        if executor is None or not image_path.is_file():
            return ""
        from .executors.base import ExecRequest
        workdir = self._dir(state["id"]) / "vision_run"
        workdir.mkdir(exist_ok=True)
        schema = {
            "type": "object",
            "properties": {"caption": {"type": "string"}},
            "required": ["caption"],
            "additionalProperties": False,
        }
        try:
            outcome = executor.start(ExecRequest(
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
                return str(outcome.structured.get("caption") or "").strip()
        except Exception:
            return ""
        return ""

    def generate_asset_image(self, session_id: str, asset_id: str, custom_prompt: str = "") -> dict[str, Any]:
        """Generate a real single image for a prop/scene/character card using the selected image provider."""
        state = self.load(session_id)
        target = next((a for a in state["assets"] if a["id"] == asset_id), None)
        if not target:
            raise Rejected("未找到该素材卡片")
        out_png, url = self._run_single_asset_image(session_id, state, target, custom_prompt)
        # Re-load latest state before saving so concurrent single-card requests never overwrite each other
        latest = self.load(session_id)
        t_latest = next((a for a in latest["assets"] if a["id"] == asset_id), None)
        if t_latest:
            t_latest["actionMode"] = "generate"
            t_latest["boundImagePath"] = out_png
            t_latest["boundImageUrl"] = url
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
            out_png, url = self._run_single_asset_image(session_id, state, asset_item)
            with save_lock:
                latest = self.load(session_id)
                t_latest = next((a for a in latest["assets"] if a["id"] == asset_item["id"]), None)
                if t_latest:
                    t_latest["actionMode"] = "generate"
                    t_latest["boundImagePath"] = out_png
                    t_latest["boundImageUrl"] = url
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
        state = self.load(session_id)
        state["models"].update({k: v for k, v in models.items() if isinstance(v, str) and v.strip()})
        return self.save(state)

    # ---------- Step 3: Build All-Image Ref2VA Prompts (no 9-grid, <= 9 images, strict label isolation) ----------
    def _extract_segment_keyframes(self, state: dict[str, Any], seg: dict[str, Any]) -> list[tuple[float, Path]]:
        """Extract 4–6 evenly spaced keyframes inside a segment so the writing model sees the real 2-second visual progression."""
        sdir = self._dir(state["id"])
        frames_dir = sdir / "frames"
        frames_dir.mkdir(exist_ok=True)
        src_path = Path(state["video"]["path"])
        dur = max(0.5, float(seg.get("duration") or 1.0))
        start = float(seg.get("start") or 0.0)
        count = max(3, min(6, int(math.ceil(dur / 2.5))))
        out: list[tuple[float, Path]] = []
        for idx in range(count):
            rel_t = dur * (idx + 0.5) / count
            abs_t = start + min(rel_t, max(0.05, dur - 0.08))
            fpath = frames_dir / f"{seg['id']}_k{idx}.jpg"
            if not fpath.is_file() and src_path.is_file():
                try:
                    subprocess.run(
                        [
                            "ffmpeg", "-v", "error", "-y",
                            "-ss", f"{abs_t:.3f}", "-i", str(src_path),
                            "-frames:v", "1", "-q:v", "4", str(fpath),
                        ],
                        check=True,
                    )
                except Exception:
                    continue
            if fpath.is_file():
                out.append((round(rel_t, 2), fpath))
        if not out:
            single = frames_dir / f"{seg['id']}.jpg"
            if single.is_file():
                out.append((round(dur * 0.45, 2), single))
        return out

    def _backfill_missing_segment_bindings(self, state: dict[str, Any], target_segment_ids: list[str] | None = None) -> bool:
        """Ensure segments missing core character/scene bindings are matched against existing assets using MULTIPLE keyframes (start/mid/end) so dust clouds or off-midpoint appearances never get missed."""
        active_assets = [a for a in state["assets"] if a.get("actionMode") in ("replace", "generate")]
        if not active_assets:
            return False
        active_chars = [a for a in active_assets if a.get("category") == "character"]
        has_active_chars = bool(active_chars)
        has_active_scenes = any(a.get("category") == "scene" for a in active_assets)

        candidate_segs = [
            seg for seg in state["segments"]
            if (not target_segment_ids or seg["id"] in target_segment_ids)
        ]
        missing_segs = []
        for seg in candidate_segs:
            sid = seg["id"]
            seg_assets = [a for a in active_assets if sid in (a.get("segments") or []) and not a.get("isAddedRole")]
            seg_chars = [a for a in seg_assets if a.get("category") == "character"]
            has_scene = any(a.get("category") == "scene" for a in seg_assets)
            # Trigger multi-frame check if segment has no non-added assets, fewer than expected main characters, missing scene,
            # or if a specific segment was explicitly requested for regeneration
            if not seg_assets or (has_active_chars and len(seg_chars) < min(2, len(active_chars))) or (has_active_scenes and not has_scene) or target_segment_ids:
                missing_segs.append(seg)
        if not missing_segs:
            return False
        executor, model_name = self._resolve_vision_executor(state, "visionModel")
        if executor is None:
            return False

        sdir = self._dir(state["id"])
        asset_catalog = "\n".join(
            f"- {a['id']}: [{a['category']}] 原片={a.get('origName', '')} -> 替换目标={a.get('boundAssetName', '')} ({a.get('boundAssetNote', '')})"
            for a in active_assets if not a.get("isAddedRole")
        )
        schema = {
            "type": "object",
            "properties": {
                "assetIds": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["assetIds"],
            "additionalProperties": False,
        }
        from .executors.base import ExecRequest
        from concurrent.futures import ThreadPoolExecutor, as_completed

        workdir = sdir / "vision_run"
        workdir.mkdir(exist_ok=True)
        valid_aids = {a["id"] for a in active_assets if not a.get("isAddedRole")}

        def _match_one_segment(seg: dict[str, Any]) -> tuple[str, list[str]]:
            sid = seg["id"]
            kfs = self._extract_segment_keyframes(state, seg)
            if not kfs:
                return sid, []
            # Pick up to 4 evenly distributed keyframes covering start, middle, and end
            if len(kfs) > 4:
                idxs = [0, len(kfs) // 3, (2 * len(kfs)) // 3, len(kfs) - 1]
                kfs = [kfs[i] for i in sorted(set(idxs))]
            kf_lines = "\n".join(f"Image {i + 1}: segment {sid} at {t:.1f}s" for i, (t, _) in enumerate(kfs))
            prompt = (
                f"请仔细查看分段 {sid}（时长 {seg['duration']:.1f}s）按时间顺序抽取的多张关键帧（覆盖开头、中段、结尾），"
                "对照下方本集已有的素材卡片清单，找出**只要在任意一帧中出现过**的全部对应素材（角色、场景、道具）。\n"
                f"已有素材清单：\n{asset_catalog}\n\n"
                f"本段多张关键帧：\n{kf_lines}\n\n"
                "注意：\n"
                "1. 只要某角色（如橘猫/白猫）在开头、中段或结尾任意一帧出现过，就必须列入 assetIds，不要因为某一帧被遮挡或烟尘挡住而漏掉！\n"
                "2. 每个分段必须包含本段出现的全部核心角色、对应主场景以及实际用到的关键道具，总数不超过 9 个。\n"
                "请严格输出 JSON 对象 {assetIds: [...]}。"
            )
            try:
                outcome = executor.start(ExecRequest(
                    run_id=f"rmk_bf_{sid}_{uuid.uuid4().hex[:6]}",
                    purpose="create",
                    kind="draft",
                    prompt=prompt,
                    schema=schema,
                    session_mode="ephemeral",
                    workdir=workdir,
                    model=model_name,
                    timeout=180,
                    images=[str(p) for _, p in kfs],
                ))
                if outcome.ok and isinstance(outcome.structured, dict):
                    aids = [aid for aid in (outcome.structured.get("assetIds") or []) if aid in valid_aids][:MAX_REF_IMAGES]
                    return sid, aids
            except Exception:
                pass
            return sid, []

        changed = False
        max_workers = min(max(1, len(missing_segs)), 5)
        results: list[tuple[str, list[str]]] = []
        if max_workers == 1:
            results = [_match_one_segment(s) for s in missing_segs]
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = [pool.submit(_match_one_segment, s) for s in missing_segs]
                for fut in as_completed(futs):
                    results.append(fut.result())

        for sid, aids in results:
            for a in state["assets"]:
                if a["id"] in aids and sid not in (a.get("segments") or []):
                    a.setdefault("segments", []).append(sid)
                    a["segments"] = sorted(set(a["segments"]))
                    changed = True
        return changed

    def _write_segment_prompt_with_model(
        self,
        state: dict[str, Any],
        seg: dict[str, Any],
        bindings: list[dict[str, Any]],
        kept_assets: list[dict[str, Any]],
    ) -> str | None:
        """Invoke user's multimodal/writing executor to author a complete pure-English 6-section H3 Ref2VA prompt from real segment keyframes."""
        executor, model_name = self._resolve_vision_executor(state, "visionModel")
        if executor is None:
            return None
        keyframes = self._extract_segment_keyframes(state, seg)
        if not keyframes:
            return None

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
        kf_lines = "\n".join(
            f"Image {idx + 1}: original clip frame at {rel_t:.1f}s (inside {dur:.1f}s segment {sid})"
            for idx, (rel_t, _) in enumerate(keyframes)
        )

        cat_rule = (
            "- CRITICAL PUGGY ROOM RULE: Cats (MILO, LEO, or any cat) NEVER speak human words. "
            "Do NOT use (S1) or <d> dialogue tags. Use only natural soft cat meows, purrs, chirps, and physical body language.\n"
            if is_puggy else ""
        )

        prompt = (
            "You are an expert MiniMax Hailuo H3 (All-Image Ref2VA) video prompt director. "
            "Study the attached chronological keyframes from the original reference video segment and write a complete, production-ready, **100% PURE ENGLISH** 6-section Ref2VA video prompt that faithfully recreates the segment's visual rhythm, camera framing, and physical action while seamlessly replacing the original subjects/scenes/props with the bound target assets.\n\n"
            f"Segment: {sid} | Duration: {dur:.1f}s | Target Aspect Ratio: {orient_word} {aspect} (Original: {orig_aspect}){reframe_note}\n"
            f"Director global instructions: {state.get('initialInstructions') or 'None'}\n\n"
            f"Attached chronological keyframes from the original segment:\n{kf_lines}\n\n"
            "Bound Reference Images for THIS segment (strictly 1-to-1):\n"
            + ("\n".join(binding_lines) if binding_lines else "- None")
            + "\n\nUnreplaced original elements (describe naturally in English without image bindings):\n"
            + ("\n".join(kept_lines) if kept_lines else "- None")
            + "\n\nExact 2-second time slots to cover in detailed_description:\n"
            + interval_lines
            + "\n\nSTRICT NON-NEGOTIABLE RULES:\n"
            "1. **100% PURE ENGLISH ONLY**: Zero Chinese characters anywhere in your output. Translate every Chinese target asset description into crisp, concrete visual English.\n"
            "2. **EXACT 6 SECTIONS**: Output plain text with these exact 6 headers in order: `subject_definitions:`, `summary:`, `retention_analysis:`, `detailed_description:`, `overall_soundscape:`, `non_diegetic_music:`.\n"
            "3. **STRICT LABEL ISOLATION, TARGET FIDELITY & CROSS-SEGMENT PROP CONSISTENCY**: `<Picture N>` may ONLY appear inside `subject_definitions:` (format: `<Subject N>: <concrete English appearance of ONE SINGLE fixed target asset>, defined by <Picture N>.`). **CRITICAL**: (a) Describe ONLY the TARGET replacement asset, NEVER copy the old original video's background or old prop appearance; (b) **NEVER write 'or' / multiple alternative options** (e.g., NEVER write 'blue basin or green basket' or 'green jujubes or golden dates' — commit to ONE single exact color, material, and shape that matches `<Picture N>` so cross-segment appearance stays 100% identical!). In ALL OTHER 5 sections, refer to them EXCLUSIVELY as `<Subject N>` — NEVER write `<Picture N>` outside `subject_definitions`, NEVER write `<Video 1>`, and NEVER call a replaced character/scene/prop by its old original name.\n"
            "4. **GENUINE 2-SECOND PROGRESSION**: In `detailed_description:`, start with a 1-sentence live-action cinematography/lighting style opener, then `[Shot 1]` (or `[Shot 1]`, `[Shot 2]` if there is a cut inside the keyframes), and write a **distinct, specific, non-repeating** visual action beat for EVERY 2-second slot listed above (total 300–480 words). Describe real camera framing, lens/lighting, subject posture, paw/hand interaction with props, facial expressions, and motion progression seen across the keyframes.\n"
            "5. **NO ABSTRACT BUZZWORDS**: Describe concrete physical visuals and motions, not vague words like 'viral', 'cinematic masterpiece', or 'high retention'.\n"
            f"{cat_rule}"
            "6. **soundscape & NO BGM**: Write concrete diegetic foley/ambient sounds in `overall_soundscape:`. For `non_diegetic_music:`, ALWAYS write `N/A` (ALL segments MUST have NO background music regardless of the original video — independent BGM is handled separately only if the director chooses).\n"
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
        workdir = self._dir(state["id"]) / "prompt_runs"
        workdir.mkdir(exist_ok=True)
        try:
            outcome = executor.start(ExecRequest(
                run_id=f"rmk_pr_{sid}_{uuid.uuid4().hex[:6]}",
                purpose="create",
                kind="draft",
                prompt=prompt,
                schema=schema,
                session_mode="ephemeral",
                workdir=workdir,
                model=model_name,
                timeout=180,
                images=[str(p) for _, p in keyframes],
            ))
            if outcome.ok and isinstance(outcome.structured, dict):
                txt = str(outcome.structured.get("promptText") or "").strip()
                if txt and "subject_definitions:" in txt and "detailed_description:" in txt:
                    return txt
        except Exception:
            return None
        return None

    def _build_single_segment_prompt(self, state: dict[str, Any], seg: dict[str, Any]) -> dict[str, Any]:
        sid = seg["id"]
        bg_descs = state.get("backgroundDescriptions", {})
        bound_assets = [
            a for a in state["assets"]
            if sid in (a.get("segments") or []) and a.get("actionMode") in ("replace", "generate")
        ][:MAX_REF_IMAGES]
        kept_assets = [
            a for a in state["assets"]
            if sid in (a.get("segments") or []) and a.get("actionMode") == "keep"
        ]

        bindings = []
        def_lines = []
        ret_lines = []
        extra_action_notes = []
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
            safe_desc = target_desc
            if re.search(r"[\u4e00-\u9fff]", safe_desc):
                safe_desc = f"Reference {a['category']} subject {idx}"
            def_lines.append(f"{subj_label}: {safe_desc}, defined by {pic_label}.")
            ret_lines.append(f"{subj_label} (appears in [Shot 1]): fully_preserved - maintain consistent appearance and identity.")
            if added_act:
                safe_act = "participating naturally in the foreground interaction" if re.search(r"[\u4e00-\u9fff]", added_act) else added_act
                extra_action_notes.append(f"In the scene, {subj_label} naturally appears: {safe_act}.")

        # Try real multimodal model authoring first
        ai_prompt_text = self._write_segment_prompt_with_model(state, seg, bindings, kept_assets)

        if ai_prompt_text:
            prompt_text = ai_prompt_text
        else:
            desc = bg_descs.get(sid) or {}
            style_line = desc.get("style") or "Live-action warm home video, soft natural lighting."
            lines = list(desc.get("lines") or [f"At 00:00.000-00:{seg['duration']:06.3f}: Main subjects act naturally."])
            subj_refs = ", ".join(b["subjectLabel"] for b in bindings)
            kept_note = " Original unreplaced background elements remain naturally described without image binding." if kept_assets else ""
            added_text = (" " + " ".join(extra_action_notes)) if extra_action_notes else ""
            detailed = f"{style_line} [Shot 1] " + " ".join(lines) + (f" Featuring {subj_refs}." if subj_refs else "") + f"{added_text}{kept_note}"
            soundscape = desc.get("soundscape") or "Natural room ambience, physical prop sounds, soft cat meows."
            target_aspect = self._target_aspect(state)
            orient_label = "Horizontal" if target_aspect in ("16:9", "4:3", "3:2", "21:9") else ("Square" if target_aspect == "1:1" else "Vertical")
            prompt_text = (
                "subject_definitions:\n" + "\n".join(def_lines) + "\n\n"
                f"summary:\n[reference generation] {orient_label} {target_aspect} live-action video ({seg['duration']:.1f}s) with all-image single references.\n\n"
                "retention_analysis:\n" + "\n".join(ret_lines) + "\n\n"
                f"detailed_description:\n{detailed}\n\n"
                f"overall_soundscape:\n{soundscape}\n\n"
                "non_diegetic_music:\nN/A"
            )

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
        validation = validate_ref2va_prompt(prompt_text, len(clean_bindings))
        return {
            "segmentId": sid,
            "duration": seg["duration"],
            "bindings": clean_bindings,
            "promptText": prompt_text,
            "validation": validation,
            "aiWritten": bool(ai_prompt_text),
        }

    def build_prompts(self, session_id: str) -> dict[str, Any]:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        state = self.load(session_id)
        if self._backfill_missing_segment_bindings(state):
            self.save(state)

        segments = list(state["segments"])
        prompts: dict[str, Any] = {}
        max_workers = min(max(1, len(segments)), 5)
        if max_workers == 1:
            for seg in segments:
                prompts[seg["id"]] = self._build_single_segment_prompt(state, seg)
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = {pool.submit(self._build_single_segment_prompt, state, seg): seg["id"] for seg in segments}
                for fut in as_completed(futs):
                    sid = futs[fut]
                    prompts[sid] = fut.result()

        # Preserve segment order
        ordered = {seg["id"]: prompts[seg["id"]] for seg in segments if seg["id"] in prompts}
        state["prompts"] = ordered
        state["step"] = 3
        return self.save(state)

    def regenerate_segment_prompt(self, session_id: str, segment_id: str) -> dict[str, Any]:
        state = self.load(session_id)
        seg = next((s for s in state["segments"] if s["id"] == segment_id), None)
        if not seg:
            raise Rejected(f"未找到分段 {segment_id}")
        if self._backfill_missing_segment_bindings(state, target_segment_ids=[segment_id]):
            self.save(state)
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
        entry["promptText"] = prompt_text
        entry["validation"] = validate_ref2va_prompt(prompt_text, len(entry.get("bindings", [])))
        return self.save(state)

    # ---------- AI Director Assistant Chat (Step 3 & Step 4: Summarize, Local Edit, Global Edit) ----------
    def _apply_prompt_edit_with_model(
        self,
        state: dict[str, Any],
        segment_id: str,
        instruction: str,
    ) -> dict[str, Any] | None:
        from . import officialh3
        from .executors.base import ExecRequest

        entry = (state.get("prompts") or {}).get(segment_id)
        if not entry:
            return None
        executor, model_name = self._resolve_vision_executor(state, "visionModel")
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
            "Return JSON with field `promptText` containing the complete revised 6-section English prompt."
        )
        schema = {
            "type": "object",
            "properties": {"promptText": {"type": "string"}},
            "required": ["promptText"],
            "additionalProperties": False,
        }
        workdir = self._dir(state["id"]) / "prompt_runs"
        workdir.mkdir(exist_ok=True)
        try:
            outcome = executor.start(ExecRequest(
                run_id=f"rmk_ed_{segment_id}_{uuid.uuid4().hex[:6]}",
                purpose="create",
                kind="draft",
                prompt=prompt,
                schema=schema,
                session_mode="ephemeral",
                workdir=workdir,
                model=model_name,
                timeout=180,
            ))
            if outcome.ok and isinstance(outcome.structured, dict):
                txt = str(outcome.structured.get("promptText") or "").strip()
                if txt and "subject_definitions:" in txt and "detailed_description:" in txt:
                    txt = officialh3.set_audio(txt, {"bgm": False}, False)
                    updated = dict(entry)
                    updated["promptText"] = txt
                    updated["validation"] = validate_ref2va_prompt(txt, len(bindings))
                    updated["aiWritten"] = True
                    return updated
        except Exception:
            return None
        return None

    def chat_with_assistant(self, session_id: str, message: str, current_segment_id: str | None = None) -> dict[str, Any]:
        """Conversational AI Director Assistant on Step 3 & Step 4: answers/summarizes or performs local/global prompt edits."""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from .executors.base import ExecRequest

        msg = message.strip()
        if not msg:
            raise Rejected("请输入您想让 AI 助手总结或修改的内容")

        state = self.load(session_id)
        prompts_map = state.get("prompts") or {}
        if not prompts_map:
            raise Rejected("尚未生成提示词，请先完成第 3 步提示词生成后再对话修改")

        executor, model_name = self._resolve_vision_executor(state, "visionModel")
        if executor is None:
            raise Rejected("当前工作台未配置可用的对话模型")

        history = list(state.get("assistantChat") or [])
        recent_hist = "\n".join(
            f"{'导演' if h.get('role') == 'user' else 'AI助手'}: {h.get('text', '')[:300]}"
            for h in history[-6:]
        )

        # Build complete full-episode digest (all segments' bindings + summary + full detailed_description) so AI never misses late-segment beats
        seg_digests = []
        for seg in state.get("segments") or []:
            sid = seg["id"]
            p = prompts_map.get(sid) or {}
            txt = str(p.get("promptText") or "")
            bnames = [f"{b['subjectLabel']}={b['name'][:18]}" for b in (p.get("bindings") or [])]
            m_sum = re.search(r"summary:\s*\n(.+?)(?:\n\n|\Z)", txt, re.S)
            m_dd = re.search(r"detailed_description:\s*\n(.+?)(?:\n\noverall_soundscape:|\Z)", txt, re.S)
            summary_s = " ".join(m_sum.group(1).split()) if m_sum else ""
            dd_s = " ".join(m_dd.group(1).split()) if m_dd else ""
            seg_digests.append(
                f"### {sid} ({seg.get('label', sid)}, {seg['duration']:.1f}s)\n"
                f"绑定: {', '.join(bnames)}\n"
                f"摘要: {summary_s}\n"
                f"完整分镜正文: {dd_s}"
            )
        cur_seg_full = ""
        if current_segment_id and current_segment_id in prompts_map:
            cur_seg_full = f"\n\n【导演当前正在查看的分段 {current_segment_id} 完整提示词】:\n{prompts_map[current_segment_id].get('promptText', '')}\n"

        router_prompt = (
            "你是 AI 导演工作台（拉片模式）的专属 AI 导演助手。导演正在第 3 步（提示词）或第 4 步（生成视频）与你对话。\n"
            "你可以做两件事：\n"
            "1. **问答与总结（mode='answer'）**：当导演让你总结剧情、查某角色（如女主人）做了什么、检查跨段道具一致性或提建议时，直接用自然通俗的大白话中文回答，edits 留空数组。\n"
            "2. **局部或全局修改提示词（mode='edit'）**：当导演明确提出修改意见（改某 1 段、改指定几段、或全局统一修改全部相关段）时，在 `edits` 中精准列出需要修改的每个 `segmentId` 及该段的具体可执行修改指令（英文或中文均可，写清楚具体怎么改），并在 `reply` 中用大白话向导演说明你修改了哪几段、具体改了什么。\n\n"
            f"当前剧集：{state.get('title')}（{state.get('projectName')}，共 {len(state.get('segments') or [])} 段）\n"
            f"最近对话记录：\n{recent_hist or '无'}\n\n"
            f"全片分段提示词总览：\n" + "\n\n".join(seg_digests) + cur_seg_full + "\n\n"
            f"导演最新指令：{msg}\n\n"
            "请严格返回 JSON：{mode: 'answer'|'edit', reply: '大白话中文回复', edits: [{segmentId, instruction}]}。"
        )
        schema = {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["answer", "edit"]},
                "reply": {"type": "string"},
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
            "required": ["mode", "reply", "edits"],
            "additionalProperties": False,
        }
        workdir = self._dir(state["id"]) / "assistant_runs"
        workdir.mkdir(exist_ok=True)
        outcome = executor.start(ExecRequest(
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
            raise Rejected(f"AI 助手暂时未能响应：{getattr(outcome, 'error', None) or '请重试'}")

        plan = outcome.structured
        mode = plan.get("mode", "answer")
        reply_text = str(plan.get("reply") or "").strip()
        raw_edits = plan.get("edits") or []
        valid_edits = [
            e for e in raw_edits
            if str(e.get("segmentId") or "") in prompts_map and str(e.get("instruction") or "").strip()
        ]

        modified_sids: list[str] = []
        failed_sids: list[str] = []
        if mode == "edit" and valid_edits:
            max_workers = min(max(1, len(valid_edits)), 5)
            results: dict[str, dict[str, Any] | None] = {}
            if max_workers == 1:
                sid0 = valid_edits[0]["segmentId"]
                results[sid0] = self._apply_prompt_edit_with_model(state, sid0, valid_edits[0]["instruction"])
            else:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futs = {
                        pool.submit(self._apply_prompt_edit_with_model, state, e["segmentId"], e["instruction"]): e["segmentId"]
                        for e in valid_edits
                    }
                    for fut in as_completed(futs):
                        sid = futs[fut]
                        results[sid] = fut.result()

            latest = self.load(session_id)
            for e in valid_edits:
                sid = e["segmentId"]
                upd = results.get(sid)
                if upd is not None:
                    latest["prompts"][sid] = upd
                    if sid not in modified_sids:
                        modified_sids.append(sid)
                else:
                    failed_sids.append(sid)
            state = latest
            if failed_sids:
                reply_text += f"\n\n（注：以下分段改写未成功，可再试一次：{', '.join(failed_sids)}）"

        now_ts = _now()
        chat_list = list(state.get("assistantChat") or [])
        chat_list.append({
            "id": "u_" + uuid.uuid4().hex[:6],
            "role": "user",
            "text": msg,
            "createdAt": now_ts,
        })
        chat_list.append({
            "id": "a_" + uuid.uuid4().hex[:6],
            "role": "assistant",
            "text": reply_text or ("已按您的要求完成修改。" if modified_sids else "已收到。"),
            "modifiedSegments": modified_sids,
            "createdAt": now_ts,
        })
        state["assistantChat"] = chat_list[-40:]
        return self.save(state)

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

        chosen = None
        if preferred and preferred not in ("h3-ref2va", "default"):
            chosen = next((a for a in rows if a["name"] == preferred and vq.key(a)), None)
        if chosen is None:
            chosen = next((a for a in rows if vq.key(a)), None)
        if chosen is None:
            return None, workflow_id
        return dict(chosen, key=vq.key(chosen)), workflow_id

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
        cap = max(1, min(cap, 10))
        with self._get_state_lock():
            sem = RemakeStore._account_sems.get(key)
            if sem is None:
                sem = threading.BoundedSemaphore(cap)
                RemakeStore._account_sems[key] = sem
            return sem

    def _run_h3_segment_worker(self, session_id: str, segment_id: str, version_no: int, account: dict[str, Any], workflow_id: str) -> None:
        """Background worker matching VideoQueue discipline: concurrency cap, live timing, upload/capacity/download retries, and zero duplicate submission."""
        import secrets
        import httpx
        from .h3online import RunningHub, overrides
        from .cloudtask import fetch_output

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
                state = self.load(session_id)
                seg = next((s for s in state["segments"] if s["id"] == segment_id), None)
                p_entry = (state.get("prompts") or {}).get(segment_id)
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
                    if not src_a:
                        raise ValueError(f"未找到绑定素材 {b['assetId']}")
                    raw, fname, sha = self._resolve_asset_image_bytes(src_a)
                    aid = f"{src_a['id']}_{idx}"
                    assets_map[aid] = {"id": aid, "name": fname, "kind": "image", "sha256": sha}
                    inputs_bytes[aid] = raw
                    refs.append({"assetId": aid, "label": f"图片{idx}"})

                aspect = state["video"].get("aspect") or "9:16"
                if aspect not in ("1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9", "21:9"):
                    aspect = "9:16"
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

                trial = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.is_file() else {"files": {}, "seed": secrets.randbelow(2**50)}
                # If a previous cloud task explicitly failed with code 805, clear taskId so manual retry can resubmit while keeping uploaded files
                if trial.get("cloudFailed"):
                    trial.pop("taskId", None)
                    trial.pop("cloudFailed", None)

                def _save_trial() -> None:
                    write_atomic(receipt_path, canonical(trial))

                with httpx.Client(timeout=120) as client:
                    hub = RunningHub(client, account["site"], account["key"])
                    if not trial.get("taskId"):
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
                            res = hub.submit(workflow_id, nodes, instance)
                            reply = res.get("data") or {}
                            tid = reply.get("taskId") if isinstance(reply, dict) else None
                            code_str = str(res.get("code") or "")
                            if tid:
                                task_id = str(tid)
                                break
                            if code_str in ("415", "421") and cap_try < max_cap_retries:
                                _patch_video({
                                    "status": "retrying",
                                    "statusText": f"云端名额已满，30秒后自动重试（第 {cap_try}/{max_cap_retries} 次）",
                                    "retryCount": cap_try,
                                })
                                time.sleep(30)
                                continue
                            msg = str(res.get("msg") or code_str or "云端未返回任务号").replace(account["key"], "[hidden]")[:300]
                            raise ValueError(f"RunningHub 提交失败：{msg}")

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
                            result = fetch_output(hub, task_id, pending, "214", file_type="mp4")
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
                        if code_str == "805":
                            trial["cloudFailed"] = True
                            _save_trial()
                        raise ValueError(f"H3 云端生成失败（返回码 {code_str}）")

                    probe_out = json.loads(
                        subprocess.check_output(
                            ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(pending)]
                        )
                    )
                    real_dur = float(probe_out.get("format", {}).get("duration") or seg["duration"])
                    if real_dur <= 0:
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

    def generate_segment_video(self, session_id: str, segment_id: str, *, dry_run: bool = False, resume_same_version: bool = False) -> dict[str, Any]:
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
            if not resume_same_version and prev.get("status") in ("queued", "uploading", "submitting", "generating", "retrying"):
                return state

            version_no = max(1, int(prev.get("version", 1))) if (resume_same_version and prev) else max(
                int(prev.get("version", 0)) + 1,
                max((int(x["version"]) for x in (prev.get("versions") or [])), default=0) + 1,
            )
            account, workflow_id = (None, "") if dry_run else self._resolve_runninghub_account(state)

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
            started_at = float(prev.get("startedAt") or now_ts) if (resume_same_version and prev.get("taskId")) else now_ts
            state["videos"][segment_id] = {
                "segmentId": segment_id,
                "status": "queued",
                "statusText": f"恢复查询原任务（{account['name']}）" if (resume_same_version and prev.get("taskId")) else f"排队等待中（{account['name']}）",
                "version": version_no,
                "versionLabel": f"R{version_no:02d}",
                "videoPath": "",
                "duration": seg["duration"],
                "channel": account["name"],
                "account": account["name"],
                "workflowId": workflow_id,
                "taskId": prev.get("taskId", "") if resume_same_version else "",
                "startedAt": started_at,
                "finishedAt": None,
                "elapsedSec": 0.0,
                "retryCount": int(prev.get("retryCount", 0)) + 1 if resume_same_version else 0,
                "error": "",
                "updatedAt": _now(),
            }
            state["step"] = max(state.get("step", 4), 4)
            saved = self.save(state)

        t = threading.Thread(
            target=self._run_h3_segment_worker,
            args=(session_id, segment_id, version_no, account, workflow_id),
            daemon=True,
        )
        t.start()
        return saved

    def retry_segment_video(self, session_id: str, segment_id: str) -> dict[str, Any]:
        """Safely retry or resume a failed/interrupted segment without double-submitting an existing RunningHub taskId."""
        return self.generate_segment_video(session_id, segment_id, resume_same_version=True)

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

    def generate_bgm(self, session_id: str, *, prompt: str = "", exclude: str = "", resume: bool = False) -> dict[str, Any]:
        """Explicitly triggered by director to generate an optional standalone BGM track via RunningHub Suno."""
        import threading

        with self._get_state_lock():
            state = self.load(session_id)
            prev = state.get("bgm") or {}
            if not resume and prev.get("status") in ("queued", "submitting", "generating", "retrying"):
                return state
            default_prompt = (
                "Lighthearted playful acoustic pizzicato strings, warm marimba, bouncy ukulele rhythm, "
                "bright comedic pet video underscore, clean instrumental, cheerful upbeat tempo."
            )
            style_prompt = prompt.strip() or str(prev.get("prompt") or "").strip() or default_prompt
            excl = exclude.strip() or str(prev.get("exclude") or "vocals, singing, lyrics, spoken word").strip()
            account, workflow_id = self._resolve_runninghub_suno(state)
            if account is None:
                raise Rejected("未配置可用的 RunningHub Key，无法调用 Suno 生成独立 BGM")

            receipt_path = self._dir(session_id) / "bgm" / "bgm_trial.json"
            if not resume and receipt_path.is_file():
                receipt_path.unlink(missing_ok=True)

            now_ts = time.time()
            state["bgm"] = {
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

        executor, model_name = self._resolve_vision_executor(state, "visionModel")
        if executor is not None:
            from .executors.base import ExecRequest
            workdir = self._dir(state["id"]) / "caption_run"
            workdir.mkdir(exist_ok=True)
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
                outcome = executor.start(ExecRequest(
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
                if outcome.ok and isinstance(outcome.structured, dict):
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
            except Exception:
                pass

        # Deterministic fallback when no executor is available (e.g. offline tests)
        fallback = []
        if timeline:
            first = timeline[0]
            fallback.append({"t0": 0.4, "t1": round(min(2.6, first["t1"] - 0.2), 2), "text": "Wait. Watch *this*.", "segmentId": first["segmentId"]})
            if len(timeline) >= 2:
                mid = timeline[len(timeline) // 2]
                t0 = round(mid["t0"] + 0.6, 2)
                t1 = round(min(t0 + 2.2, mid["t1"] - 0.2), 2)
                if t1 > t0 + 0.5:
                    fallback.append({"t0": t0, "t1": t1, "text": "Things escalated *fast*.", "segmentId": mid["segmentId"]})
        return fallback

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
        state = self.load(session_id)
        sdir = self._dir(session_id)
        fc_dir = sdir / "finecut"
        fc_dir.mkdir(exist_ok=True)

        clip_files = []
        for seg in state["segments"]:
            v = state["videos"].get(seg["id"])
            p = Path(v["videoPath"]) if (v and v.get("videoPath") and Path(v["videoPath"]).is_file()) else Path(seg.get("clipPath") or "")
            if not p.is_file():
                raise Rejected(f"分段 {seg['id']} 尚未生成视频")
            clip_files.append(str(p))

        # Concatenate segments into cut_raw.mov
        concat_txt = fc_dir / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{c}'" for c in clip_files) + "\n", encoding="utf-8")
        raw_mov = fc_dir / "cut_raw.mov"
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

            burned = workbench_run._burn_optional_captions(
                fc_dir,
                {"captionStyle": caption_style, "captions": cap_list},
                {"captionStyle": caption_style, "captions": cap_list},
                _TL,
            )
            final_src = fc_dir / burned

        # 1. Optional independent BGM mix (ONLY when director explicitly enabled useInFinecut)
        main_with_audio = fc_dir / "main_mixed.mp4"
        bgm = state.get("bgm") or {}
        bgm_path = Path(bgm.get("audioPath") or "") if bgm.get("useInFinecut") else None
        if bgm_path and bgm_path.is_file():
            gain_db = float(bgm.get("gainDb", -14))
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
        else:
            shutil.copy2(final_src, main_with_audio)

        # 2. Append packaged PUGGY ROOM brand outro (2s vertical EndSting / 10s 16:9 EndScreen) when enabled
        use_outro = state["finecut"].get("includeBrandOutro", "puggy" in (state.get("projectName") or "").lower()) if include_brand_outro is None else bool(include_brand_outro)
        # Marketing projects strictly forbid brand outro per system rules 3.2
        if "营销" in (state.get("projectName") or ""):
            use_outro = False
        final_mp4 = fc_dir / f"{state['id']}_成片.mp4"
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
                subprocess.run(
                    [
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
                        str(final_mp4),
                    ],
                    check=True,
                )
        if not outro_used_path:
            shutil.copy2(main_with_audio, final_mp4)

        state["finecut"].update({
            "captionStyle": caption_style,
            "captions": cap_list,
            "includeBrandOutro": use_outro,
            "brandOutroFile": Path(outro_used_path).name if outro_used_path else "",
            "outputVideo": str(final_mp4),
            "renderedAt": _now(),
        })

        # Automatically generate unified 4-platform publishing copy (identical format to Normal Mode Stage 10)
        state["publishCopy"] = self._build_publish_copy(state)
        state["step"] = 5
        return self.save(state)

    def regenerate_publish_copy(self, session_id: str) -> dict[str, Any]:
        state = self.load(session_id)
        state["publishCopy"] = self._build_publish_copy(state)
        return self.save(state)

    def _build_publish_copy(self, state: dict[str, Any]) -> dict[str, Any]:
        is_puggy = "puggy" in (state.get("projectName") or "").lower()
        target_aspect = self._target_aspect(state)
        is_long_16_9 = target_aspect == "16:9"
        timeline = self._compute_final_timeline(state)
        total_dur = timeline[-1]["t1"] if timeline else float(state["video"].get("duration") or 0)

        def _mmss(sec: float) -> str:
            s = max(0, int(round(sec)))
            return f"{s // 60:02d}:{s % 60:02d}"

        beat_lines = []
        default_chapters = []
        for idx, item in enumerate(timeline):
            ts = _mmss(item["t0"])
            beat_lines.append(f"- {item['label']} ({ts} – {_mmss(item['t1'])}): {item['summary']}")
            if idx == 0 or idx % max(1, len(timeline) // 6) == 0 or idx == len(timeline) - 1:
                short_lbl = item["summary"].split(".")[0][:42].strip() or item["label"]
                default_chapters.append({"at": ts, "label": short_lbl})
        if default_chapters:
            default_chapters[0]["at"] = "00:00"
        story_digest = "\n".join(beat_lines) or f"A {total_dur:.0f}s comedy video featuring the project characters."

        executor, model_name = self._resolve_vision_executor(state, "visionModel")
        if executor is not None and beat_lines:
            from .executors.base import ExecRequest
            workdir = self._dir(state["id"]) / "publish_run"
            workdir.mkdir(exist_ok=True)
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
                    "youtube": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                            "tags": {"type": "string"},
                        },
                        "required": ["title", "description", "tags"],
                        "additionalProperties": False,
                    },
                    "facebook": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                            "topics": {"type": "string"},
                        },
                        "required": ["title", "description", "topics"],
                        "additionalProperties": False,
                    },
                    "instagram": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string"},
                            "topics": {"type": "string"},
                        },
                        "required": ["description", "topics"],
                        "additionalProperties": False,
                    },
                    "tiktok": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                            "hashtags": {"type": "string"},
                            "tags": {"type": "string"},
                        },
                        "required": ["title", "description", "hashtags", "tags"],
                        "additionalProperties": False,
                    },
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
                outcome = executor.start(ExecRequest(
                    run_id="rmk_pub_" + uuid.uuid4().hex[:8],
                    purpose="create",
                    kind="draft",
                    prompt=prompt,
                    schema=schema,
                    session_mode="ephemeral",
                    workdir=workdir,
                    model=model_name,
                    timeout=120,
                ))
                if outcome.ok and isinstance(outcome.structured, dict):
                    res = outcome.structured
                    yt_raw = res.get("youtube") or {}
                    fb_raw = res.get("facebook") or {}
                    ig_raw = res.get("instagram") or {}
                    tt_raw = res.get("tiktok") or {}

                    yt_title = publishing.sanitize_youtube_text(yt_raw.get("title") or res.get("storyTitle") or "")[:100]
                    yt_desc = publishing.sanitize_youtube_text(yt_raw.get("description") or "")
                    if is_long_16_9 and "00:00" not in yt_desc and default_chapters:
                        yt_desc = yt_desc + "\n\n" + publishing.format_chapters_block(default_chapters)
                    while len(yt_desc.encode("utf-8")) > 5000:
                        yt_desc = yt_desc[:-20].rstrip()
                    yt_tags = publishing.trim_youtube_tags(yt_raw.get("tags") or "", limit=500)

                    fb_topics = publishing.format_plain_topics(fb_raw.get("topics") or "", max_count=5)
                    ig_topics = publishing.format_plain_topics(ig_raw.get("topics") or "", max_count=5)
                    ig_budget = max(200, 2200 - len(ig_topics) - 20)
                    ig_desc = str(ig_raw.get("description") or "").strip()[:ig_budget]

                    platforms = {
                        "youtube": {
                            "platform": "YouTube",
                            "title": yt_title,
                            "description": yt_desc,
                            "hashtags": "",
                            "tags": yt_tags,
                        },
                        "facebook": {
                            "platform": "Facebook",
                            "title": str(fb_raw.get("title") or res.get("storyTitle") or "").strip()[:255],
                            "description": str(fb_raw.get("description") or "").strip()[:63000],
                            "hashtags": fb_topics,
                            "tags": "",
                        },
                        "instagram": {
                            "platform": "Instagram",
                            "title": "",
                            "description": ig_desc,
                            "hashtags": ig_topics,
                            "tags": "",
                        },
                        "tiktok": {
                            "platform": "TikTok",
                            "title": str(tt_raw.get("title") or res.get("storyTitle") or "").strip()[:100],
                            "description": str(tt_raw.get("description") or "").strip(),
                            "hashtags": str(tt_raw.get("hashtags") or "").strip(),
                            "tags": str(tt_raw.get("tags") or "").strip(),
                        },
                    }
                    return {
                        "storyTitle": str(res.get("storyTitle") or yt_title).strip(),
                        "aspectRatio": target_aspect,
                        "hasYouTubeTimestamps": is_long_16_9,
                        "platforms": platforms,
                        "markdown": publishing.format_unified_platforms_markdown(platforms),
                        "aiWritten": True,
                        "updatedAt": _now(),
                    }
            except Exception:
                pass

        # Fallback when no model executor is available (e.g. offline unit tests)
        raw_title = state.get("title", "New Video").replace("拉片 · ", "").strip()
        is_gibberish = bool(re.fullmatch(r"[A-Za-z0-9_\-]{18,}", raw_title))
        title_base = "MILO & LEO's Backyard Adventure" if (is_gibberish and is_puggy) else ("Playful Story" if is_gibberish else raw_title)
        if is_puggy:
            title = f"PUGGY ROOM | MILO & LEO: {title_base}"
            body = "Watch MILO and LEO turn an ordinary day into pure comedy! Visit https://puggyroom.com for more daily MILO & LEO moments."
            fixed = ["PUGGY ROOM", "MILO", "LEO"]
            tags = ["orange cat", "tabby cat", "funny cats", "cute cat video", "cat shorts", "pet comedy", "cat storytelling"]
            extra = {
                "public_topics": "PuggyRoom, MiloAndLeo, OrangeCat, TabbyCat, FunnyCats",
                "facebook_topics": "PuggyRoom, MiloAndLeo, CatLovers, FunnyCats",
                "instagram_topics": "PuggyRoom, MiloAndLeo, OrangeCat, TabbyCat, FunnyCats",
                "tiktok_topics": "PuggyRoom, MiloAndLeo, CatsOfTikTok, OrangeCat, FunnyCats",
            }
        else:
            title = f"{state.get('projectName', 'Studio')} | {title_base}"
            body = f"Watch our latest short story: {title_base}."
            fixed = [state.get("projectName", "Studio")]
            tags = ["short film", "storytelling", "video shorts"]
            extra = {}
        platforms = publishing.build_unified_platforms(
            title,
            body,
            tags,
            extra_fields=extra,
            fixed_tags=fixed,
            aspect_ratio=target_aspect,
            chapters=default_chapters if is_long_16_9 else None,
        )
        return {
            "aspectRatio": target_aspect,
            "hasYouTubeTimestamps": is_long_16_9,
            "platforms": platforms,
            "markdown": publishing.format_unified_platforms_markdown(platforms),
            "aiWritten": False,
            "updatedAt": _now(),
        }
