"""Shot / segment timing on an integer-millisecond base.

Cards, tables and the segment bar all read the same shot list: a segment's length is the sum of
its shots, segments run back to back in order, and the episode total is derived the same way.
"""
import copy

from .storage import canonical, sha256_bytes

MIN_SEGMENT_MS = 5_000
MAX_SEGMENT_MS = 15_000
SEGMENT_STEP_MS = 1_000
V2_SHOT_PREFIX = "v2:"


def canonical_shot(shot: dict) -> dict:
    """Return shot business fields excluding episode-wide global `order`."""
    return {k: v for k, v in shot.items() if k != "order"}


def shot_fingerprint(shot: dict) -> str:
    """Order-independent fingerprint of a shot's business fields."""
    return sha256_bytes(canonical(canonical_shot(shot)))


def ordered_segment_units(plan: dict | None) -> dict[str, dict]:
    """Build per-segment metadata + playback-ordered shots excluding global `shot['order']`."""
    segs = sorted((plan or {}).get("segments", []), key=lambda s: s.get("order", 0))
    units = {s["id"]: dict(segment=s, shots=[]) for s in segs}
    for shot in sorted((plan or {}).get("shots", []), key=lambda s: s.get("order", 0)):
        sid = shot.get("segment")
        if sid in units:
            units[sid]["shots"].append(canonical_shot(shot))
    return units


def shot_reference_drifts(old: dict | None, new: dict | None, *, segment_ids=None) -> list[dict]:
    """Detect intra-plan cross-shot or frame-asset references whose target shot moved or changed."""
    if not old or not new:
        return []
    old_shots = {s["id"]: s for s in old.get("shots", []) if isinstance(s, dict) and s.get("id")}
    new_shots = {s["id"]: s for s in new.get("shots", []) if isinstance(s, dict) and s.get("id")}
    old_segs = {s["id"]: s for s in old.get("segments", []) if isinstance(s, dict) and s.get("id")}
    new_by_seg_action = {}
    for s in new.get("shots", []):
        if isinstance(s, dict) and s.get("segment") and isinstance(s.get("action"), str) and s["action"].strip():
            new_by_seg_action.setdefault((s["segment"], s["action"]), []).append(s["id"])

    def matching_destinations(old_shot: dict) -> list[str]:
        action = old_shot.get("action")
        seg_id = old_shot.get("segment")
        if not isinstance(action, str) or not action.strip() or not seg_id:
            return []
        return [sid for sid in new_by_seg_action.get((seg_id, action), []) if sid != old_shot.get("id")]

    scope = set(segment_ids) if segment_ids is not None else None
    drifts = []
    for sh in sorted(new.get("shots", []), key=lambda s: s.get("order", 0)):
        seg_id = sh.get("segment")
        if scope is not None and seg_id not in scope:
            continue
        old_sh = old_shots.get(sh["id"])
        for cue in sh.get("dialogueCues") or []:
            if not isinstance(cue, dict):
                continue
            tid = cue.get("throughShot")
            if not isinstance(tid, str) or not tid or tid == sh["id"]:
                continue
            if tid not in new_shots:
                drifts.append(dict(
                    kind="dialogue_cue_ref", segment=seg_id, shotId=sh["id"], targetShotId=tid,
                    oldAction=(old_shots.get(tid) or {}).get("action", ""), newAction="", movedToShotId=None,
                    reason=f"{sh['id']} 的对白跨镜目标 {tid} 已不在当前方案中，须核对对白落点",
                ))
            elif tid in old_shots and old_shots[tid].get("action") != new_shots[tid].get("action"):
                had_old = bool(old_sh and any(isinstance(c, dict) and c.get("throughShot") == tid for c in old_sh.get("dialogueCues") or []))
                matches = matching_destinations(old_shots[tid])
                if had_old or matches:
                    moved = matches[0] if len(matches) == 1 else None
                    drifts.append(dict(
                        kind="dialogue_cue_ref", segment=seg_id, shotId=sh["id"], targetShotId=tid,
                        oldAction=old_shots[tid].get("action", ""), newAction=new_shots[tid].get("action", ""),
                        movedToShotId=moved,
                        reason=f"{sh['id']} 的对白跨镜目标 {tid} 原动作已变化或顺延" + (f"（原动作现位于 {moved}）" if moved else ""),
                    ))
        for field in ("startAssetId", "endAssetId"):
            asset_id = sh.get(field)
            if asset_id and old_sh and old_sh.get(field) == asset_id and old_sh.get("action") != sh.get("action"):
                matches = matching_destinations(old_sh)
                moved = matches[0] if len(matches) == 1 else None
                drifts.append(dict(
                    kind="shot_frame_asset", segment=seg_id, shotId=sh["id"], field=field, assetVersionId=asset_id,
                    oldAction=old_sh.get("action", ""), newAction=sh.get("action", ""), movedToShotId=moved,
                    reason=f"{sh['id']} 的首尾帧资产引用 {field} 仍指旧图，但镜头动作已变化" + (f"（原动作现位于 {moved}）" if moved else ""),
                ))
    for seg in sorted(new.get("segments", []), key=lambda s: s.get("order", 0)):
        seg_id = seg["id"]
        if scope is not None and seg_id not in scope:
            continue
        old_seg_cells = (old_segs.get(seg_id) or {}).get("cells") or []
        for cell in seg.get("cells") or []:
            if not isinstance(cell, dict):
                continue
            tid = cell.get("shotId")
            if not isinstance(tid, str) or not tid:
                continue
            if tid not in new_shots:
                drifts.append(dict(
                    kind="plan_grid_cell", segment=seg_id, cell=cell.get("cell"), shotId=tid,
                    oldAction=(old_shots.get(tid) or {}).get("action", ""), newAction="", movedToShotId=None,
                    reason=f"{seg_id} 第 {cell.get('cell')} 格指向的镜号 {tid} 已不在当前方案中",
                ))
            elif tid in old_shots and old_shots[tid].get("action") != new_shots[tid].get("action"):
                had_old = any(isinstance(c, dict) and c.get("shotId") == tid and c.get("visual") == cell.get("visual") for c in old_seg_cells)
                matches = matching_destinations(old_shots[tid])
                if had_old or matches:
                    moved = matches[0] if len(matches) == 1 else None
                    drifts.append(dict(
                        kind="plan_grid_cell", segment=seg_id, cell=cell.get("cell"), shotId=tid,
                        oldAction=old_shots[tid].get("action", ""), newAction=new_shots[tid].get("action", ""),
                        movedToShotId=moved,
                        reason=f"{seg_id} 第 {cell.get('cell')} 格绑定的 {tid} 动作已变化" + (f"（原动作现位于 {moved}）" if moved else ""),
                    ))
    return drifts

def shooting_contract():
    return (f"剧本同时按播放顺序提供顶层 shootingSegments 数组：每项 duration_ms、action、dialogue、sound、startState、endState。单场或动作原文唯一时工作台自动定位，其他情况用 sceneId 指明所属场次。新段号和段序由系统生成，局部修订沿用指定目标。"
            f"当前提交入口每拍摄段 {MIN_SEGMENT_MS//1000}–{MAX_SEGMENT_MS//1000} 秒、{SEGMENT_STEP_MS//1000} 秒步长，不要求用满。"
            "完整 scenes 保留；按动作结果与对白语义先拆拍摄段，段落覆盖原剧情，不新增故事。短动作可合段，不加无效等待。"
            "分镜继承该段号和预算，再在段内展开观看窗口；提示词照分镜表达。锁定原文时仅补顶层制作拆分，不改 scenes 或准确对白。")



def layout(plan: dict) -> dict:
    segments = sorted(plan.get("segments", []), key=lambda s: s["order"])
    shots = plan.get("shots", [])
    by_seg = {s["id"]: [] for s in segments}
    for shot in sorted(shots, key=lambda s: (s.get("order", 0))):
        if shot["segment"] not in by_seg:
            raise ValueError(f"镜头 {shot['id']} 指向不存在的生成段 {shot['segment']}")
        by_seg[shot["segment"]].append(shot)
    clock, out_segments, out_shots = 0, [], {}
    for seg in segments:
        local = 0
        for shot in by_seg[seg["id"]]:
            out_shots[shot["id"]] = dict(segment=seg["id"], seg_start_ms=local, seg_end_ms=local + shot["duration_ms"],
                                         start_ms=clock + local, end_ms=clock + local + shot["duration_ms"])
            local += shot["duration_ms"]
        out_segments.append(dict(id=seg["id"], start_ms=clock, end_ms=clock + local, duration_ms=local,
                                 shots=[s["id"] for s in by_seg[seg["id"]]], strategy=seg.get("strategy", "flex")))
        clock += local
    return dict(segments=out_segments, shots=out_shots, total_ms=clock)


def segment_scenes(script):
    """Resolve original segments, including script views grouped for video generation."""
    known = {s['id'] for s in script.get('scenes', [])}
    sources = {}
    for group in script.get('shootingSegments') or []:
        if not isinstance(group, dict):
            continue
        for seg in group.get('sourceSegments') or [group]:
            if isinstance(seg, dict) and isinstance(seg.get('id'), str) and isinstance(seg.get('sceneId'), str):
                sources.setdefault(seg['id'], set()).add(seg['sceneId'])
    return {sid: next(iter(ids)) for sid, ids in sources.items() if len(ids) == 1 and ids <= known}


def shot_scene(shot, sources):
    origin = shot.get('origin') if isinstance(shot.get('origin'), dict) else {}
    return sources.get(shot.get('sourceSegment') or shot.get('segment'), origin.get('scene'))


def script_budget(script, plan, segments):
    """Attribute each shot to its script segment, falling back to legacy shot origins."""
    scenes = {scene["id"]: scene for scene in script.get("scenes", [])}
    sources = segment_scenes(script)
    source_text = {}
    for scene_id, scene in scenes.items():
        fields = (scene.get(k) for k in ("action", "performance", "choice", "response", "change",
                                         "payoff", "dialogue", "sound"))
        source_text[scene_id] = [line for field in fields for line in (field if isinstance(field, list) else [field])
                                 if isinstance(line, str)]
    shots = {shot["id"]: shot for shot in plan.get("shots", [])}
    rows, traced = [], set()
    for segment in segments:
        by_scene = {}
        for shot_id in segment["shots"]:
            shot = shots[shot_id]
            origin = shot.get("origin") if isinstance(shot.get("origin"), dict) else {}
            scene_id = shot_scene(shot, sources)
            if not isinstance(scene_id, str):
                scene_id = None
            scene = scenes.get(scene_id)
            group = by_scene.setdefault(scene_id, dict(scene=scene_id, known=scene is not None,
                                                       duration_ms=0, shots=[], unverifiedQuotes=[]))
            group["duration_ms"] += shot["duration_ms"]
            group["shots"].append(shot_id)
            quote = origin.get("line")
            if scene is not None:
                traced.add(scene_id)
            if not isinstance(quote, str) or not quote.strip() or not any(quote in line for line in source_text.get(scene_id, [])):
                group["unverifiedQuotes"].append(shot_id)
        rows.append(dict(segment=segment["id"], episode_start_ms=segment["start_ms"],
                         duration_ms=segment["duration_ms"], scenes=list(by_scene.values())))
    return dict(segments=rows, total_ms=sum(r["duration_ms"] for r in rows),
                scenesOutsideSelection=[key for key in scenes if key not in traced])


def check(plan: dict, packaging: bool = False) -> list[dict]:
    """Structural problems as [{segment, problem}]; packaging adds the H3 5–15 s integer rule."""
    problems = []
    ids = [s["id"] for s in plan.get("shots", [])]
    if len(set(ids)) != len(ids):
        problems.append(dict(segment=None, problem="镜号重复"))
    seg_ids = [s["id"] for s in plan.get("segments", [])]
    if len(set(seg_ids)) != len(seg_ids):
        problems.append(dict(segment=None, problem="段号重复"))
    try:
        lay = layout(plan)
    except ValueError as exc:
        return problems + [dict(segment=None, problem=str(exc))]
    for seg in lay["segments"]:
        d = seg["duration_ms"]
        if d <= 0:
            problems.append(dict(segment=seg["id"], problem="生成段为空"))
        elif d > MAX_SEGMENT_MS:
            problems.append(dict(segment=seg["id"], problem=f"生成段 {d / 1000:g} 秒，超过 15 秒，须在动作完成处拆段"))
        elif packaging and (d % SEGMENT_STEP_MS or not MIN_SEGMENT_MS <= d <= MAX_SEGMENT_MS):
            problems.append(dict(segment=seg["id"], problem=f"打包要求 5–15 秒整数，当前 {d / 1000:g} 秒"))
    return problems


def preview(old: dict | None, new: dict) -> dict:
    """What changes if `new` is adopted instead of `old`: mapping, shifts, joints and downstream items."""
    new_lay = layout(new)
    if not old:
        return dict(totalBefore=None, totalAfter=new_lay["total_ms"], changedSegments=[s["id"] for s in new_lay["segments"]],
                    shifted=[], joints=[], removed=[], added=[s["id"] for s in new_lay["segments"]], downstream=[], shotReferenceDrifts=[])
    old_lay = layout(old)
    old_seg = {s["id"]: s for s in old_lay["segments"]}
    new_seg = {s["id"]: s for s in new_lay["segments"]}
    old_units = ordered_segment_units(old)
    new_units = ordered_segment_units(new)
    changed = {sid for sid in set(old_units) | set(new_units) if old_units.get(sid) != new_units.get(sid)}
    shifted = [dict(segment=sid, startBefore=old_seg[sid]["start_ms"], startAfter=new_seg[sid]["start_ms"])
               for sid in new_seg if sid in old_seg and old_seg[sid]["start_ms"] != new_seg[sid]["start_ms"]]
    old_order = [s["id"] for s in old_lay["segments"]]
    old_pairs = {(old_order[i], old_order[i + 1]) for i in range(len(old_order) - 1)}

    def _side_attr_changed(sid: str, drop_key: str) -> bool:
        if sid not in old_units or sid not in new_units:
            return True
        old_s = {k: v for k, v in old_units[sid]["segment"].items() if k != drop_key}
        new_s = {k: v for k, v in new_units[sid]["segment"].items() if k != drop_key}
        return old_s != new_s

    def _edge_shot_changed(sid: str, index: int) -> bool:
        old_s = old_units.get(sid, {}).get("shots") or []
        new_s = new_units.get(sid, {}).get("shots") or []
        if not old_s or not new_s:
            return old_s != new_s
        return old_s[index] != new_s[index]

    order = [s["id"] for s in new_lay["segments"]]
    joints = sorted({
        (left, right)
        for left, right in zip(order, order[1:])
        if (left, right) not in old_pairs
        or _side_attr_changed(left, "startState")
        or _edge_shot_changed(left, -1)
        or _side_attr_changed(right, "endState")
        or _edge_shot_changed(right, 0)
    })
    removed = sorted(set(old_seg) - set(new_seg))
    added = sorted(set(new_seg) - set(old_seg))
    downstream = []
    for sid in sorted(changed - set(removed)):
        downstream += [dict(target=f"提示词 {sid}", reason="段内镜头或时长变化，TXT 时间句需复核"),
                       dict(target=f"关键帧 {sid}", reason="段内动作时刻变化")]
    if shifted or old_lay["total_ms"] != new_lay["total_ms"]:
        downstream += [dict(target="声音与音乐对位表", reason="全片时间变化"),
                       dict(target="发布包对位时间", reason="全片时间变化")]
    return dict(totalBefore=old_lay["total_ms"], totalAfter=new_lay["total_ms"], changedSegments=sorted(changed),
                shifted=shifted, joints=[list(j) for j in joints], removed=removed, added=added, downstream=downstream,
                shotReferenceDrifts=shot_reference_drifts(old, new))


def split_segment(plan: dict, segment_id: str, first_shot_of_second: str) -> tuple[dict, dict]:
    """Split one segment before the given shot. Returns (new plan, id mapping)."""
    new = copy.deepcopy(plan)
    seg = next(s for s in new["segments"] if s["id"] == segment_id)
    shots = sorted([s for s in new["shots"] if s["segment"] == segment_id], key=lambda s: s["order"])
    idx = [s["id"] for s in shots].index(first_shot_of_second)
    if idx == 0:
        raise ValueError("拆分点须在段内动作完成处，不能是首镜")
    a, b = segment_id + "a", segment_id + "b"
    for s in new["segments"]:
        if s["order"] > seg["order"]:
            s["order"] += 1
    new["segments"].remove(seg)
    new["segments"] += [dict(seg, id=a), dict(seg, id=b, order=seg["order"] + 1)]
    for i, shot in enumerate(shots):
        shot["segment"] = a if i < idx else b
    return new, {segment_id: [a, b]}
