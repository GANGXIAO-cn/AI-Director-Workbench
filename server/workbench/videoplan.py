"""Use the episode's own expert to find visible state changes before dispatch."""
from collections import Counter
from dataclasses import replace
import fcntl
import json
import re
from pathlib import Path
import sqlite3
import time

from jsonschema import ValidationError, validate

from .executors.base import ExecRequest
from .storage import canonical, file_sha256, sha256_bytes, write_atomic
from .videosegment import episode_expert, script_segments

PLAN_VERSION = 2
PLAN_TIMEOUT = 15 * 60

# The planner holds planning.lock per delivery. Publish a snapshot for the
# local status thread only while a request is live, never across a restart.
_active_requests = {}


def planning_progress(folder, failures=0, retry_at=None):
    active = _active_requests.get(folder)
    if active:
        return dict(active, retries=failures)
    if not failures:
        return None
    # The first failed round is the initial attempt. A scheduled retry does
    # not count until it starts. A format correction stays in the same round.
    progress = dict(retries=failures - 1, retryAt=retry_at or None)
    if (folder / "continuity-plan.json").is_file():
        return dict(progress, complete=True, retries=failures)
    try:
        partial = json.loads((folder / "continuity-plan-partial.json").read_bytes())
        if isinstance(partial, dict) and isinstance(partial.get("decisions"), list):
            progress.update(confirmed=len(partial["decisions"]), total=partial.get("total"))
    except (OSError, ValueError):
        pass  # An absent/unreadable checkpoint must not hide recovery controls.
    return progress


class RetryablePlanError(ValueError):
    """The expert service could not finish this request yet."""


def delivery_reader(root, delivery, manifest_hash):
    """Check files against an already identified package. This grants no dispatch rights."""
    m = json.loads((root / "manifest.json").read_bytes())
    if sha256_bytes(canonical(m)) != manifest_hash or m["deliveryId"] != delivery:
        raise ValueError("交付清单发生变化")

    def read(rel):
        path = root / rel
        if file_sha256(path) != m["files"][rel]:
            raise ValueError("采用版本发生变化")
        return json.loads(path.read_bytes()) if path.suffix == ".json" else path.read_text()

    return m, read


def material(data, delivery, legacy_index=False):
    with sqlite3.connect(
        (data / "workbench.sqlite").as_uri() + "?mode=ro", uri=True
    ) as db:
        row = db.execute(
            "SELECT relpath,manifest_hash FROM delivery WHERE id=? AND state='deliverable'",
            (delivery,),
        ).fetchone()
    if not row:
        raise ValueError("请选择有效图文交付")
    m, read = delivery_reader(data / row[0], delivery, row[1])
    episode = read("episode.json")
    packets = m.get("workbench", {}).get("shotReferencePackets", {})
    if not legacy_index:
        packets = episode.get("workbench", {}).get("shotReferencePackets", packets)
    assets = {a["id"]: a for a in episode["assets"]}
    from .videochannels import max_images
    class Slots(dict):
        limit = max_images(episode)
    slots = Slots()
    slots.limits = {}
    for s in episode["segments"]:
        packet_path = packets.get(s["id"])
        packet = read(packet_path) if packet_path else {}
        observed = {r["asset_id"]: r.get("visual_review", {})
                    for seg in packet.get("segments", []) if legacy_index or seg["id"] == s["id"]
                    for r in seg["references"]}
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
        profile = episode.get("videoProfile") or {}
        if profile:
            others = len(s["references"]) - len(slots[s["id"]])
            slots.limits[s["id"]] = min(slots.limit, profile.get("maxTotal", slots.limit + others) - others)
    return slots, read


def validate_plan(slots, dependencies):
    from .videoqueue import VideoQueue

    grouped = {}
    for dep in dependencies:
        grouped.setdefault(dep["target"], []).append(dep)
    for target, group in grouped.items():
        try:
            limit = getattr(slots, "limits", {}).get(target, getattr(slots, "limit", 9))
            VideoQueue.validate_deps(slots, target, group, limit)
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
            if re.search(r"Image\s*\d+|<(?:Picture|Subject) \d+>|图片\s*\d+|图\s*\d+", line)]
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
    if getattr(slots, "limits", None):
        context["maxImagesBySegment"] = slots.limits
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
    from .structure import bind_decisions
    decisions = bind_decisions(slots, decisions)
    valid, errors = {}, []
    counts = Counter(row["target"] for row in decisions
                     if isinstance(row, dict) and isinstance(row.get("target"), str))
    item_schema = decision_schema()["properties"]["decisions"]["items"]
    for item in decisions:
        try:
            validate(item, item_schema)
            target = item["target"]
            # Neither copy is authoritative. The expert must resolve this target,
            # even if only one of the two proposed decisions passed its schema.
            if target not in slots or counts[target] != 1:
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


def recover_plan_reply(data, req, attempt):
    """A planning work directory belongs to one immutable delivery and is locked by plan()."""
    from .mediarequests import next_attempt
    from .videoreview import MediaSubmissionUnknown
    from .executors.responses_api import decode_output, retrieve_background
    from .local_credentials import LocalCredentials
    from .providers import OPENAI_BASE, provider_key

    number = next_attempt(req.workdir, req.purpose, base_attempt=attempt)
    marker = req.workdir / f"api-dispatch-{number}.json"
    if not marker.is_file():
        # The process may stop after the API saved a completed answer but before
        # plan() checkpointed its decisions. Only replay the exact logical request.
        previous = req.workdir / f"api-dispatch-{number - 1}.json"
        raw = req.workdir.parent / f"raw-response-{number - 1}.txt"
        if previous.is_file() and raw.is_file():
            saved = json.loads(previous.read_bytes())
            if (saved.get("runId") == req.run_id and saved.get("state") == "returned"
                    and saved.get("responseStatus") == "completed" and not saved.get("parseError")):
                return decode_output(raw.read_text(), saved.get("reportedModel"))
        return None
    prior = json.loads(marker.read_bytes())
    if prior.get("state") != "submitted":
        return None
    provider = prior.get("provider", "")
    if not (prior.get("api") == "responses" and prior.get("background")
            and prior.get("responseId") and provider.startswith("api:")):
        raise MediaSubmissionUnknown("承接分析请求结果未知，保留原回执和已完成段；可按原流程恢复未完成的分析")
    with sqlite3.connect((data / "workbench.sqlite").as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        config = db.execute("SELECT * FROM api_provider WHERE id=?", (provider[4:],)).fetchone()
    if (not config or config["binding"] != prior.get("binding")
            or config["base_url"].rstrip("/") != OPENAI_BASE):
        raise MediaSubmissionUnknown("承接分析原连接不可用，原任务已保留")
    key = provider_key(dict(config), LocalCredentials(data)) if config["auth"] == "bearer" else None
    if config["auth"] == "bearer" and not key:
        raise MediaSubmissionUnknown("承接分析原连接缺少凭证，原任务已保留")
    result = retrieve_background(replace(req, attempt=number), prior, key)
    if result.ok:
        return result
    if result.error_class == "pending":
        raise RetryablePlanError(result.diagnostic)
    if result.error_class == "submission_unknown":
        raise MediaSubmissionUnknown(result.diagnostic)
    raise ValueError(result.diagnostic)


def plan(data: Path, delivery, folder):
    receipt = folder / "continuity-plan.json"
    partial = folder / "continuity-plan-partial.json"
    work = folder / "planning" / "work"
    index_marker = work.parent / "episode-reference-index.v1"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "planning.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Old requests and partial decisions were keyed on the outer manifest's index.
        # Pin the input format before the first dispatch, including across a restart.
        legacy_index = not index_marker.exists() and (
            receipt.is_file() or partial.is_file() or work.is_dir()
        )
        slots, read = material(data, delivery, legacy_index)
        if receipt.is_file():
            saved = json.loads(receipt.read_bytes())
            # A delivery is immutable. Recovery must reuse its decision, including
            # legacy plans, even when the algorithm or selected model has changed.
            return validate_plan(slots, saved["dependencies"])
        context, stamp = plan_context(slots, read, None)
        from .expertrules import media_context, check_media_hold
        check_media_hold(data, delivery)
        rules = media_context(data, delivery, 'package')
        if rules:
            context = dict(context, expertRules=rules)
            stamp = sha256_bytes(canonical([stamp, rules]))
        schema = decision_schema()
        if not legacy_index and not index_marker.exists():
            write_atomic(index_marker, b"episode.json\n")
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
            f"适合追加时用下一个空位，最多 {getattr(slots,'limit',9)} 张；有 maxImagesBySegment 时按该段更小上限。无法合理安放时不要猜换。note 说明需要从来源原片观察、承接的具体状态，供工作台核对和改写镜头。"
            + json.dumps(context, ensure_ascii=False),
            schema,
            "ephemeral",
            work,
            timeout=PLAN_TIMEOUT,
        )
        retained, unresolved = {}, []
        if partial.is_file():
            previous = json.loads(partial.read_bytes())
            if previous.get("hash") == stamp:
                retained, problems = checked_decisions(slots, context, previous.get("decisions", []))
                unresolved = previous.get("unresolved") or problems
        from .mediarequests import run_call
        from .videoreview import MediaCallError, MediaSubmissionUnknown
        for attempt in (1, 2):
            if len(retained) == len(slots) and not unresolved:
                break
            if len(retained) == len(slots):
                req = replace(req, prompt=req.prompt + "\n已知段的决定均已保留。只核对多余项，若无需补段，返回空 decisions。"
                              + json.dumps(unresolved, ensure_ascii=False))
            if retained:
                req = replace(req, run_id="video-plan-" + sha256_bytes(canonical([stamp, retained]))[:16],
                    prompt=req.prompt + "\n以下各段决定已保存，原样沿用；只补齐其余段，不得改写已完成段："
                    + json.dumps(list(retained.values()), ensure_ascii=False))
            _active_requests[folder] = dict(startedAt=time.time(), timeout=req.timeout,
                                            confirmed=len(retained), total=len(slots))
            try:
                answer = recover_plan_reply(data, req, attempt)
                if answer is None:
                    executor, slot, connection, _ = episode_expert(data, delivery)
                    req.model, req.effort, req.connection = slot.get("model"), slot.get("effort"), connection
                    try:
                        answer, _ = run_call(
                            executor, req, base_attempt=attempt, error_prefix="承接分析失败：",
                            unknown_message="承接分析请求结果未知，已停止自动重试；手动恢复可重新提交未完成承接分析，保留已完成分段决定",
                            retryable_classes=("network", "empty_response", "timeout", "quota"),
                        )
                    except MediaSubmissionUnknown:
                        answer = recover_plan_reply(data, req, attempt)
                        if answer is None:
                            raise
                    except MediaCallError as exc:
                        raise RetryablePlanError(str(exc)) from exc
            finally:
                _active_requests.pop(folder, None)
            try:
                validate(answer.structured, dict(type="object", required=["decisions"],
                    additionalProperties=False, properties=dict(decisions={"type": "array"})))
                submitted = answer.structured["decisions"]
                # Completed segment decisions survive a partial or malformed reply.
                merged = [*(d for d in submitted if not isinstance(d, dict)
                            or not isinstance(d.get("target"), str) or d["target"].strip() not in retained),
                          *retained.values()]
                valid, errors = checked_decisions(slots, context, merged)
                for target, decision in retained.items():
                    valid[target] = decision
                retained = valid
                unresolved = errors
                write_atomic(partial, canonical(dict(hash=stamp, total=len(slots), decisions=list(retained.values()),
                                                     unresolved=unresolved)))
                if errors:
                    raise ValueError("；".join(errors))
                break
            except (ValidationError, ValueError) as exc:
                reason = exc.message if isinstance(exc, ValidationError) else str(exc)
                if attempt == 2:
                    raise RetryablePlanError("承接方案仍需补正，将沿用已完成段接续：" + reason) from exc
                req = replace(req, attempt=2, run_id=req.run_id+"-repair", prompt=req.prompt
                              + "\n请保留有效承接，仅修正以下校验问题。连续追加允许一次占用多个相邻空位。\n"
                              + reason + "\n原方案：" + json.dumps(answer.structured, ensure_ascii=False))
        deps = [dict(d, target=s, required=True) for s in slots for d in retained[s]["dependencies"]]
        validate_plan(slots, deps)
        write_atomic(receipt, canonical(dict(version=PLAN_VERSION, hash=stamp, dependencies=deps,
                                            decisions=[retained[s] for s in slots])))
        return deps
