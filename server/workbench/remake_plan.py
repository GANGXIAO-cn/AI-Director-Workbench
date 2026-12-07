"""Whole-episode unified adaptation planning between Step 1 vision observation and Step 2 card wall."""
import hashlib
import json
from typing import Any

from jsonschema import ValidationError, validate

from .errors import Rejected
from .executors.base import ExecRequest
from .storage import canonical, write_atomic


PLAN_FILENAME = "adaptation_plan.json"


def _schema(strict: bool = False) -> dict[str, Any]:
    segment_plan = {
        "type": "object",
        "properties": {
            "segmentId": {"type": "string"},
            "actionSummary": {"type": "string"},
        },
        "required": ["segmentId", "actionSummary"],
    }
    entity = {
        "type": "object",
        "properties": {
            "origName": {"type": "string"},
            "targetName": {"type": "string"},
            "designNote": {"type": "string"},
            "imagePromptEn": {"type": "string"},
            "segments": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["origName", "targetName", "designNote", "imagePromptEn", "segments"],
    }
    prop_item = {
        "type": "object",
        "properties": {
            "origName": {"type": "string"},
            "stateLabel": {"type": "string"},
            "targetName": {"type": "string"},
            "designNote": {"type": "string"},
            "imagePromptEn": {"type": "string"},
            "segments": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["origName", "stateLabel", "targetName", "designNote", "imagePromptEn", "segments"],
    }
    root = {
        "type": "object",
        "properties": {
            "overallConcept": {"type": "string"},
            "segmentPlans": {"type": "array", "items": segment_plan},
            "characters": {"type": "array", "items": entity},
            "scenes": {"type": "array", "items": entity},
            "props": {"type": "array", "items": prop_item},
        },
        "required": ["overallConcept", "segmentPlans", "characters", "scenes", "props"],
    }
    if strict:
        for obj in (root, segment_plan, entity, prop_item):
            obj["additionalProperties"] = False
            obj["required"] = list(obj["properties"])
    return root


def needs_plan(recognized: dict[str, Any]) -> bool:
    if not recognized:
        return False
    if recognized.get("props") or recognized.get("scenes"):
        return True
    chars = recognized.get("characters") or []
    return any(not str(c.get("suggestedReplaceName") or "").strip() for c in chars)


def _observation_payload(state: dict[str, Any], recognized: dict[str, Any]) -> dict[str, Any]:
    obs_map = state.get("backgroundDescriptions") or {}
    seg_entities = recognized.get("segmentEntities") or {}
    segments_summary = []
    for seg in state.get("segments") or []:
        sid = seg["id"]
        obs = obs_map.get(sid) or {}
        ents = seg_entities.get(sid) or {}
        segments_summary.append({
            "segmentId": sid,
            "bounds": [seg.get("start"), seg.get("end")],
            "brief": obs.get("brief") or (recognized.get("segmentBriefs") or {}).get(sid, ""),
            "lines": obs.get("lines") or [],
            "characters": [{"origName": x.get("origName", ""), "visualDesc": x.get("visualDesc", "")}
                           for x in ents.get("characters", [])],
            "scenes": [{"origName": x.get("origName", ""), "visualDesc": x.get("visualDesc", "")}
                       for x in ents.get("scenes", [])],
            "props": [{"origName": x.get("origName", ""), "visualDesc": x.get("visualDesc", "")}
                      for x in ents.get("props", [])],
        })
    return {
        "projectName": str(state.get("projectName") or "").strip(),
        "initialInstructions": str(state.get("initialInstructions") or "").strip(),
        "storyTheme": str(recognized.get("storyTheme") or "").strip(),
        "segments": segments_summary,
    }


def compute_basis_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(payload)).hexdigest()


def _validate_plan(raw: dict[str, Any], state: dict[str, Any]) -> list[str]:
    seg_ids = [s["id"] for s in (state.get("segments") or [])]
    seg_set = set(seg_ids)
    errors: list[str] = []

    if not str(raw.get("overallConcept") or "").strip():
        errors.append("overallConcept 不能为空，须给出贯穿全片的统一改编方案")

    seg_plans = raw.get("segmentPlans") or []
    seen_seg_plans: set[str] = set()
    for item in seg_plans:
        sid = str(item.get("segmentId") or "").strip()
        summary = str(item.get("actionSummary") or "").strip()
        if sid not in seg_set:
            errors.append(f"segmentPlans 包含不存在的段号：{sid or '(空)'}")
            continue
        if not summary:
            errors.append(f"segmentPlans 缺少 {sid} 的 actionSummary")
            continue
        seen_seg_plans.add(sid)
    missing_seg_plans = [sid for sid in seg_ids if sid not in seen_seg_plans]
    if missing_seg_plans:
        errors.append("segmentPlans 漏写了以下分段：" + "、".join(missing_seg_plans))

    for kind in ("characters", "scenes", "props"):
        for item in raw.get(kind) or []:
            orig = str(item.get("origName") or "").strip()
            target = str(item.get("targetName") or "").strip()
            label = f"{orig}/{target}" if target and target != orig else (orig or target or "(未命名)")
            if not orig:
                errors.append(f"{kind} 中存在缺少 origName 的条目")
            segs = item.get("segments")
            if not isinstance(segs, list) or not segs:
                errors.append(f"{kind}「{label}」缺少实际段号 segments")
                continue
            bad = [s for s in segs if not isinstance(s, str) or s not in seg_set]
            if bad:
                errors.append(f"{kind}「{label}」包含不存在的段号：{'、'.join(str(b) for b in bad)}")

    return errors


def _normalize_plan(raw: dict[str, Any], state: dict[str, Any], recognized: dict[str, Any]) -> dict[str, Any]:
    seg_ids = [s["id"] for s in (state.get("segments") or [])]
    seg_set = set(seg_ids)

    seg_plans_by_id = {}
    for item in raw.get("segmentPlans") or []:
        sid = str(item.get("segmentId") or "").strip()
        summary = str(item.get("actionSummary") or "").strip()
        if sid in seg_set and summary:
            seg_plans_by_id[sid] = summary

    def normalize_entities(kind: str, allow_state: bool) -> list[dict[str, Any]]:
        observed = recognized.get(kind) or []
        obs_by_key = {str(x.get("origName") or "").strip().casefold(): x for x in observed if str(x.get("origName") or "").strip()}
        out = []
        covered = set()
        seen_cards = set()
        for item in raw.get(kind) or []:
            orig = str(item.get("origName") or "").strip()
            if not orig:
                continue
            key = orig.casefold()
            src = obs_by_key.get(key)
            if src:
                orig = str(src.get("origName") or orig).strip()
            state_label = str(item.get("stateLabel") or "").strip() if allow_state else ""
            target_name = str(item.get("targetName") or "").strip()
            design_note = str(item.get("designNote") or "").strip()
            prompt_en = str(item.get("imagePromptEn") or "").strip()
            segs = list(dict.fromkeys(s for s in (item.get("segments") or []) if isinstance(s, str) and s in seg_set))
            dedup_key = (key, state_label.casefold(), target_name.casefold(), tuple(segs))
            if dedup_key in seen_cards:
                continue
            seen_cards.add(dedup_key)
            covered.add(key)
            entry = {
                "origName": orig,
                "suggestedReplaceName": target_name,
                "diffDesign": design_note or (src.get("diffDesign") if src else "") or (src.get("visualDesc") if src else "") or target_name or orig,
                "visualDesc": (src.get("visualDesc") if src else "") or design_note or orig,
                "imagePromptEn": prompt_en or (src.get("imagePromptEn") if src else ""),
                "segments": segs,
                "representativeSegment": segs[0],
            }
            if allow_state and state_label:
                entry["stateLabel"] = state_label
            out.append(entry)
        # Preserve any observed entity omitted by the planner so nothing is silently dropped.
        for key, src in obs_by_key.items():
            if key not in covered:
                segs = list(dict.fromkeys(s for s in (src.get("segments") or seg_ids[:1]) if s in seg_set)) or seg_ids[:1]
                out.append({
                    "origName": str(src.get("origName") or "").strip(),
                    "suggestedReplaceName": str(src.get("suggestedReplaceName") or "").strip(),
                    "diffDesign": str(src.get("diffDesign") or src.get("visualDesc") or "").strip(),
                    "visualDesc": str(src.get("visualDesc") or "").strip(),
                    "imagePromptEn": str(src.get("imagePromptEn") or "").strip(),
                    "segments": segs,
                    "representativeSegment": segs[0],
                })
        return out

    return {
        "overallConcept": str(raw.get("overallConcept") or "").strip(),
        "segmentPlans": {sid: seg_plans_by_id[sid] for sid in seg_ids if sid in seg_plans_by_id},
        "characters": normalize_entities("characters", allow_state=False),
        "scenes": normalize_entities("scenes", allow_state=False),
        "props": normalize_entities("props", allow_state=True),
    }


def plan_adaptation(store, state: dict[str, Any], recognized: dict[str, Any]) -> dict[str, Any]:
    """Generate or reuse a cached whole-episode adaptation plan from complete observations."""
    payload = _observation_payload(state, recognized)
    basis_hash = compute_basis_hash(payload)
    cache_path = store._dir(state["id"]) / PLAN_FILENAME

    if cache_path.is_file():
        try:
            saved = json.loads(cache_path.read_bytes())
            if saved.get("basisHash") == basis_hash and isinstance(saved.get("plan"), dict):
                return saved
        except (ValueError, OSError):
            pass

    executor, model = store._resolve_role(state, "writing")
    strict = getattr(executor, "name", None) == "codex"
    schema = _schema(strict=strict)
    seg_ids = [s["id"] for s in (state.get("segments") or [])]

    base_prompt = (
        "你是拉片改造项目的总美术与道具统筹。下面提供了本集全部分段的原片客观画面观察与导演初始要求。\n"
        "请通读全片所有分段后，一次性制定贯穿全片、前后完全连贯的统一改编方案，确保开场备料、过程处理、下锅与最终装盘对应同一套菜品/主料/道具逻辑，严禁不同分段各自为政。\n\n"
        "严格要求：\n"
        f"1. 本集实际段号仅限：{', '.join(seg_ids)}。segmentPlans 必须覆盖全部段号；每个实体的 segments 只能使用上述真实段号，严禁虚构段号。\n"
        "2. overallConcept：用简体中文概括全片统一的改编总方案（若涉及做饭，必须定死唯一一道具体成品菜、主料、裹料/酱汁和配菜，从头到尾一致）。\n"
        "3. segmentPlans：逐段列出每段按统一方案改编后的核心动作与道具承接。\n"
        "4. characters / scenes / props：\n"
        "   - origName 必须与原片观察中的名称完全一致。\n"
        "   - 同一道具在各段外观一致时，合并为一条并列出全部出现的 segments。\n"
        "   - 同一食材或道具在不同阶段外观确实发生明显变化（如整颗生料 → 切块/裹粉 → 成品装盘）时，按需要拆成多条 props，共用原片 origName，在 stateLabel 注明阶段状态（如“整颗备料”“裹粉生料”“成品装盘”），并只把每条绑定到真正用到该状态的 segments。\n"
        "   - 给导演看的 overallConcept、actionSummary、origName、stateLabel、targetName、designNote 必须全部使用简体中文（保留 MILO、LEO 等角色专名）；targetName 必须是简短名词（如“褐蘑菇”“意式香醋挤瓶”），不要写成长句指令；完整外观与改造说明写在 designNote。\n"
        "   - 只有 imagePromptEn 使用纯英文，具体描述单张白底/场景参考图的唯一确定外观，禁止出现 or 或二选一表述。\n"
        "   - 覆盖全部原片观察到的角色、场景和主要道具，不要遗漏。\n\n"
        "全片原片观察与导演初始要求：\n"
        + json.dumps(payload, ensure_ascii=False)
    )

    work = store._dir(state["id"]) / "adaptation_plan_run" / basis_hash[:12]
    work.mkdir(parents=True, exist_ok=True)
    prompt = base_prompt
    last_errors: list[str] = []
    structured: dict[str, Any] | None = None

    for attempt in range(1, 4):
        request = ExecRequest(
            run_id=f"remake-plan-{basis_hash[:12]}-a{attempt}",
            purpose="create",
            kind="draft",
            prompt=prompt,
            schema=schema,
            session_mode="ephemeral",
            workdir=work,
            model=model,
            timeout=240,
            attempt=attempt,
        )
        outcome = store._model_call(state, "writing", executor, request)
        if not outcome.ok or not isinstance(outcome.structured, dict):
            raise Rejected(outcome.diagnostic or "全片统一改编方案生成失败")
        try:
            validate(outcome.structured, schema)
        except ValidationError as exc:
            last_errors = [f"JSON 结构无效：{exc.message}"]
        else:
            last_errors = _validate_plan(outcome.structured, state)
        if not last_errors:
            structured = outcome.structured
            break
        prompt = (
            base_prompt
            + "\n\n前次回复存在以下问题：\n"
            + json.dumps(last_errors, ensure_ascii=False)
            + "\n前次回复：\n"
            + json.dumps(outcome.structured, ensure_ascii=False)
            + f"\n请只补正上述问题并重新返回完整 JSON。实际段号仅限：{', '.join(seg_ids)}，并补全所有分段的 segmentPlans。"
        )

    if structured is None:
        raise Rejected("全片统一改编方案校验未通过：" + "；".join(last_errors))

    plan = _normalize_plan(structured, state, recognized)
    envelope = {"basisHash": basis_hash, "plan": plan}
    write_atomic(cache_path, canonical(envelope))
    return envelope


def select_segment_references(
    store,
    state: dict[str, Any],
    seg: dict[str, Any],
    candidates: list[dict[str, Any]],
    max_images: int = 9,
) -> list[dict[str, Any]]:
    """When a segment has more than max_images bound assets, keep core roles/scenes and select key props."""
    if len(candidates) <= max_images:
        return list(candidates)

    sid = seg["id"]
    locked: list[dict[str, Any]] = []
    optional: list[dict[str, Any]] = []
    for asset in candidates:
        if asset.get("category") == "character" or asset.get("isAddedRole"):
            locked.append(asset)
        elif asset.get("category") == "scene" and not any(a.get("category") == "scene" for a in locked):
            locked.append(asset)
        else:
            optional.append(asset)

    if len(locked) >= max_images:
        return locked[:max_images]

    remaining = max_images - len(locked)
    if len(optional) <= remaining:
        return locked + optional

    obs = (state.get("backgroundDescriptions") or {}).get(sid) or {}
    adaptation = state.get("adaptationPlan") or {}
    seg_plan = (adaptation.get("segmentPlans") or {}).get(sid, "")
    cand_briefs = [
        {
            "id": a["id"],
            "category": a.get("category", "prop"),
            "origName": a.get("origName", ""),
            "targetName": a.get("boundAssetName") or a.get("title", ""),
            "stateLabel": a.get("stateLabel", ""),
            "note": a.get("boundAssetNote", ""),
            "segmentCount": len(a.get("segments") or []),
            "hasImage": bool(a.get("boundImageUrl")),
        }
        for a in optional
    ]
    basis = {
        "segmentId": sid,
        "remaining": remaining,
        "brief": obs.get("brief", ""),
        "lines": obs.get("lines") or [],
        "overallConcept": adaptation.get("overallConcept", ""),
        "segPlan": seg_plan,
        "candidates": cand_briefs,
    }
    bhash = hashlib.sha256(canonical(basis)).hexdigest()
    cache_dir = store._dir(state["id"]) / "ref_selection"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{sid}-{bhash[:12]}.json"

    picked_ids: list[str] = []
    if cache_path.is_file():
        try:
            saved = json.loads(cache_path.read_bytes())
            if saved.get("basisHash") == bhash and isinstance(saved.get("selectedIds"), list):
                picked_ids = saved["selectedIds"]
        except (ValueError, OSError):
            picked_ids = []

    opt_by_id = {a["id"]: a for a in optional}
    if not picked_ids:
        executor, model = store._resolve_role(state, "writing")
        strict = getattr(executor, "name", None) == "codex"
        schema: dict[str, Any] = {
            "type": "object",
            "properties": {
                "selectedIds": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["selectedIds"],
        }
        if strict:
            schema["additionalProperties"] = False
        prompt = (
            f"当前分段 {sid} 共有 {len(candidates)} 张候选参考图，超出单段 {max_images} 张上限。"
            f"核心角色与主场景已自动保留（占 {len(locked)} 张），请从下面候选道具/场景中选出本段最关键的 {remaining} 张。\n"
            "选择原则：\n"
            "1. 优先保住本段直接交互的核心食材、关键动作道具、已改编目标道具、阶段状态卡和最终成品装盘图。\n"
            "2. 次要背景摆件、通用容器或本段只一闪而过的配角物件可以舍弃。\n"
            f"3. selectedIds 只能填写候选列表中的 id，最多 {remaining} 个，按重要度排序。\n\n"
            + json.dumps(basis, ensure_ascii=False)
        )
        work = cache_dir / f"{sid}-{bhash[:12]}-work"
        work.mkdir(parents=True, exist_ok=True)
        request = ExecRequest(
            run_id=f"remake-refs-{sid}-{bhash[:12]}",
            purpose="create",
            kind="draft",
            prompt=prompt,
            schema=schema,
            session_mode="ephemeral",
            workdir=work,
            model=model,
            timeout=120,
        )
        try:
            outcome = store._model_call(state, "writing", executor, request)
            if outcome.ok and isinstance(outcome.structured, dict):
                raw_ids = outcome.structured.get("selectedIds") or []
                picked_ids = [i for i in dict.fromkeys(raw_ids) if isinstance(i, str) and i in opt_by_id][:remaining]
        except Exception:
            picked_ids = []
        if picked_ids:
            write_atomic(cache_path, canonical({"basisHash": bhash, "selectedIds": picked_ids}))

    selected = [opt_by_id[i] for i in picked_ids if i in opt_by_id]
    if len(selected) < remaining:
        # Deterministic fallback fill: prioritize state-specific, explicitly adapted, and segment-focused cards.
        chosen_set = {a["id"] for a in selected}
        rest = [a for a in optional if a["id"] not in chosen_set]
        rest.sort(key=lambda a: (
            0 if a.get("stateLabel") else 1,
            0 if (a.get("boundAssetName") and a.get("boundAssetName") != a.get("origName")) else 1,
            len(a.get("segments") or []),
        ))
        selected.extend(rest[: remaining - len(selected)])
    return locked + selected[:remaining]

