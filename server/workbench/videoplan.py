"""Use the episode's own expert to find visible state changes before dispatch."""
from dataclasses import replace
import fcntl
import json
import re
from pathlib import Path
import sqlite3

from jsonschema import ValidationError, validate

from .executors.base import ExecRequest
from .storage import canonical, file_sha256, sha256_bytes, write_atomic
from .videosegment import episode_expert, script_segments

PLAN_VERSION = 2


class RetryablePlanError(ValueError):
    """The expert service could not finish this request yet."""


def material(data, delivery):
    with sqlite3.connect(
        (data / "workbench.sqlite").as_uri() + "?mode=ro", uri=True
    ) as db:
        row = db.execute(
            "SELECT relpath,manifest_hash FROM delivery WHERE id=? AND state='deliverable'",
            (delivery,),
        ).fetchone()
    if not row:
        raise ValueError("请选择有效图文交付")
    root = data / row[0]
    m = json.loads((root / "manifest.json").read_bytes())
    if sha256_bytes(canonical(m)) != row[1] or m["deliveryId"] != delivery:
        raise ValueError("交付清单发生变化")

    def read(rel):
        path = root / rel
        if file_sha256(path) != m["files"][rel]:
            raise ValueError("采用版本发生变化")
        return json.loads(path.read_bytes()) if path.suffix == ".json" else path.read_text()

    episode = read("episode.json")
    assets = {a["id"]: a for a in episode["assets"]}
    slots = {}
    for s in episode["segments"]:
        packet_path = m.get("workbench", {}).get("shotReferencePackets", {}).get(s["id"])
        packet = read(packet_path) if packet_path else {}
        observed = {r["asset_id"]: r.get("visual_review", {})
                    for seg in packet.get("segments", []) for r in seg["references"]}
        slots[s["id"]] = []
        for ref in sorted(s["references"], key=lambda r: r["upload_order"]):
            a = assets[ref["asset_id"]]
            if a["type"] != "image":
                continue
            evidence = observed.get(a["id"], {})
            slots[s["id"]].append(dict(
                name=a["name"], asset=a["id"],
                protected=bool(a.get("fixed_role") or a.get("category") in ("identity", "grid")),
                role=ref.get("role", ""), shots=ref.get("shots", []),
                windows=ref.get("windows", []),
                observation={k: evidence[k] for k in ("observed", "prominent_props", "other_uses") if k in evidence},
            ))
    return slots, read


def validate_plan(slots, dependencies):
    from .videoqueue import VideoQueue

    grouped = {}
    for dep in dependencies:
        grouped.setdefault(dep["target"], []).append(dep)
    for target, group in grouped.items():
        try:
            VideoQueue.validate_deps(slots, target, group)
        except ValueError as exc:
            positions = ", ".join(str(d["slot"]) for d in group)
            raise ValueError(f"{target}（图位 {positions}）：{exc}") from exc
    return dependencies


def plan_context(slots, read, slot):
    script = read("交接来源/剧本.json")
    board = read("交接来源/制作方案.json")
    episode = read("episode.json")
    prompt_refs = {}
    for segment in episode.get("segments", []):
        prompt = read(segment["prompt"])
        # Exact reference mentions only; this is extraction, not a continuity judgment.
        prompt_refs[segment["id"]] = [line for line in prompt.splitlines()
            if re.search(r"<(?:Picture|Subject) \d+>|图片\s*\d+|图\s*\d+", line)]
    context = dict(
        segments=script_segments(script, board),
        segmentPurposes=[{k: s[k] for k in ("id", "purpose", "omit") if k in s}
                         for s in board.get("segments", [])],
        shots=[
            {k: s[k] for k in ("id", "segment", "action", "continuity", "attention", "propStates", "visibleRoles") if k in s}
            for s in board["shots"]
        ],
        images=slots,
        promptReferences=prompt_refs,
    )
    return context, sha256_bytes(canonical([PLAN_VERSION, context]))


def decision_schema():
    dependency = dict(type="object", additionalProperties=False, properties=dict(
        source={"type": "string"}, slot={"type": "integer"}, note={"type": "string", "minLength": 1},
        shots={"type": "array", "minItems": 1, "items": {"type": "string"}},
        insufficient={"type": "string", "minLength": 1}, impact={"type": "string", "minLength": 1}),
        required=["source", "slot", "note", "shots", "insufficient", "impact"])
    item = dict(type="object", additionalProperties=False, properties=dict(
        target={"type": "string"}, decision={"enum": ["独立生成", "等待来源"]},
        reason={"type": "string", "minLength": 1}, dependencies={"type": "array", "items": dependency}),
        required=["target", "decision", "reason", "dependencies"])
    return dict(type="object", additionalProperties=False, required=["decisions"],
                properties=dict(decisions=dict(type="array", items=item)))


def checked_decisions(slots, context, decisions):
    valid, errors = {}, []
    item_schema = decision_schema()["properties"]["decisions"]["items"]
    for item in decisions:
        try:
            validate(item, item_schema)
            target = item["target"]
            if target not in slots or target in valid:
                raise ValueError("未知或重复的目标段：" + target)
            deps = item["dependencies"]
            if bool(deps) != (item["decision"] == "等待来源"):
                raise ValueError(target + "：决定与承接列表不一致")
            shots = {s["id"] for s in context["shots"] if s.get("segment") == target}
            if any(set(d["shots"]) - shots for d in deps):
                raise ValueError(target + "：承接用途引用了本段以外的镜头")
            validate_plan(slots, [dict(d, target=target) for d in deps])
            valid[target] = item
        except (ValidationError, ValueError) as exc:
            errors.append(str(exc))
    missing = [s for s in slots if s not in valid]
    if missing:
        errors.append("缺少有效决定：" + "、".join(missing))
    return valid, errors


def plan(data: Path, delivery, folder):
    slots, read = material(data, delivery)
    receipt = folder / "continuity-plan.json"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "planning.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if receipt.is_file():
            saved = json.loads(receipt.read_bytes())
            # A delivery is immutable. Recovery must reuse its decision, including
            # legacy plans, even when the algorithm or selected model has changed.
            return validate_plan(slots, saved["dependencies"])
        executor, slot, connection, _ = episode_expert(data, delivery)
        context, stamp = plan_context(slots, read, slot)
        schema = decision_schema()
        work = folder / "planning" / "work"
        work.mkdir(parents=True, exist_ok=True)
        req = ExecRequest(
            "video-plan-" + stamp[:16],
            "video_continuity",
            "review",
            "你是本集专家。在现有一次承接规划中，对 images 中每一段明确决定独立生成或等待来源，不可漏段。"
            "先比较后段实际绑定图、用途、作用镜头、已确认 observation、提示词引用和分镜要求。"
            "分镜预定状态不等于图片已观察到的状态；缺少历史观察不代表图无效，也不得编造观察或重新评图。"
            "同一角色、道具外形、房间或画风本身不足以要求等待；已有绑定参考足够就独立生成。"
            "只在必须继承前段实际产生的状态且现有输入不足时选择等待来源，选直接产生该状态的较早段，不按相邻段号串联。"
            "独立段 dependencies 填 []，reason 写明依据。必要承接须说明具体状态 note、本段镜号 shots、现有输入为何不足 insufficient、观众会看错什么 impact。"
            "不要用减少依赖条数作为目标，也不能将没有绑定到本段的标准素材当成已提供的参考。"
            "slot 是目标段的图片编号，从1开始，优先替换承担同一道具状态的旧图，保留固定身份图、分镜九宫格、场景与其他必需参考；"
            "适合追加时用下一个空位，最多九张，无法合理安放时不要猜换。note 说明需要从来源原片观察、承接的具体状态，供工作台核对和改写镜头。"
            + json.dumps(context, ensure_ascii=False),
            schema,
            "ephemeral",
            work,
            slot.get("model"),
            slot.get("effort"),
            connection=connection,
        )
        retained = {}
        partial = folder / "continuity-plan-partial.json"
        if partial.is_file():
            previous = json.loads(partial.read_bytes())
            if previous.get("hash") == stamp:
                retained, _ = checked_decisions(slots, context, previous.get("decisions", []))
        for attempt in (1, 2):
            if retained:
                req = replace(req, run_id="video-plan-" + sha256_bytes(canonical([stamp, retained]))[:16],
                    prompt=req.prompt + "\n以下各段决定已保存，原样沿用；只补齐其余段，不得改写已完成段："
                    + json.dumps(list(retained.values()), ensure_ascii=False))
            executor, slot, connection, _ = episode_expert(data, delivery)
            req.model, req.effort, req.connection = slot.get("model"), slot.get("effort"), connection
            req.attempt = attempt
            answer = executor.start(req)
            if not answer.ok:
                message = "承接分析失败：" + str(answer.diagnostic)[:300]
                if answer.error_class in ("network", "empty_response", "timeout", "quota"):
                    raise RetryablePlanError(message)
                raise ValueError(message)
            try:
                validate(answer.structured, dict(type="object", required=["decisions"],
                    additionalProperties=False, properties=dict(decisions={"type": "array"})))
                submitted = answer.structured["decisions"]
                # Completed segment decisions survive a partial or malformed reply.
                merged = [*(d for d in submitted if not isinstance(d, dict) or d.get("target") not in retained),
                          *retained.values()]
                valid, errors = checked_decisions(slots, context, merged)
                for target, decision in retained.items():
                    valid[target] = decision
                retained = valid
                write_atomic(partial, canonical(dict(hash=stamp, decisions=list(retained.values()))))
                if errors:
                    raise ValueError("；".join(errors))
                deps = [dict(d, target=s, required=True) for s in slots for d in retained[s]["dependencies"]]
                validate_plan(slots, deps)
                break
            except (ValidationError, ValueError) as exc:
                reason = exc.message if isinstance(exc, ValidationError) else str(exc)
                if attempt == 2:
                    raise RetryablePlanError("承接方案仍需补正，将沿用已完成段接续：" + reason) from exc
                req = replace(req, attempt=2, run_id=req.run_id+"-repair", prompt=req.prompt
                              + "\n请保留有效承接，仅修正以下校验问题。连续追加允许一次占用多个相邻空位。\n"
                              + reason + "\n原方案：" + json.dumps(answer.structured, ensure_ascii=False))
        write_atomic(receipt, canonical(dict(version=PLAN_VERSION, hash=stamp, dependencies=deps,
                                            decisions=[retained[s] for s in slots])))
        return deps
