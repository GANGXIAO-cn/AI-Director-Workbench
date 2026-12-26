"""Compile an adopted delivery, generate a segment and review its actual media."""
import json
import secrets
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

from .executors.base import supports_images
from .production_steps import step
from .cloudtask import GenerationTimedOut, fetch_output, timing, VIDEO_GENERATION_TIMEOUT, VIDEO_WAIT_MESSAGE
from .h3online import RunningHub, overrides, prompt_for_segment
from .storage import canonical, file_sha256, sha256_bytes, write_atomic

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "resources/h3-packager"))
import packager


class UploadRetryPending(Exception):
    """A reference upload failed before any video submission was attempted."""


def frozen_delivery(data, delivery):
    with sqlite3.connect(
        (data / "workbench.sqlite").resolve().as_uri() + "?mode=ro", uri=True
    ) as db:
        row = db.execute(
            "SELECT relpath,manifest_hash,state FROM delivery WHERE id=?", (delivery,)
        ).fetchone()
    if not row or row[2] != "deliverable":
        raise ValueError("请选择当前有效交付")
    root = (data / row[0]).resolve()
    manifest = json.loads((root / "manifest.json").read_bytes())
    if (
        sha256_bytes(canonical(manifest)) != row[1]
        or manifest["deliveryId"] != delivery
    ):
        raise ValueError("交付清单与登记版本不同")
    return root, manifest


def load_segment(data, delivery, sid):
    root, manifest = frozen_delivery(data, delivery)
    project = packager.load_project(str(root / "00_图文对照.html"))
    if sha256_bytes(project["raw"]) != manifest["files"]["episode.json"]:
        raise ValueError("交付剧集版本已改变")
    episode = project["data"]
    if episode.get("videoChannel") == "none":
        raise ValueError("本集已选择不生成视频")
    if episode.get("videoChannel","h3") != "h3":
        from . import falvideo
        return falvideo.load(project, manifest, sid)
    _, package, inputs = packager.package_contents(project, [sid])
    seg = package["segments"][0]
    source = next(x for x in project["data"]["segments"] if x["id"] == sid)
    if file_sha256(root / source["prompt"]) != manifest["files"][source["prompt"]]:
        raise ValueError("提示词与采用版本不同")
    assets = {a["id"]: a for a in package["assets"]}
    if source.get("prompt_format") == "happywan":
        # Keep the selected manuscript intact. Only the transport/graph is H3.
        from . import h3export
        from .videoformats import native_label
        paths = {a["id"]:root/a["path"] for a in episode["assets"]}
        totals = {"audio":0, "video":0}
        for ref in seg["refs"]:
            ref["label"] = native_label(ref["label"])
            asset = assets[ref["assetId"]]
            kind = asset["kind"]
            if kind in totals:
                totals[kind] += h3export.media_duration(paths[asset["id"]],kind,asset["name"])
                if totals[kind] > 15:
                    raise ValueError("H3 同类参考音视频总时长不能超过 15 秒")
    else:
        seg["prompt"] = prompt_for_segment(
            seg["prompt"], seg["refs"], {k: v["kind"] for k, v in assets.items()},
            source.get("prompt_format") == "h3_official",
        )
    if project["data"].get("videoProfile"):
        seg["videoProfile"] = project["data"]["videoProfile"]
    return seg, assets, inputs


from weakref import WeakValueDictionary

_workbenches = WeakValueDictionary()

def register_workbench(workbench):
    _workbenches[workbench.db_path.resolve()] = workbench

def episode_expert(data, delivery, role="expert", stage="package"):
    from .filmroles import selections
    from .executors.cli import CodexExecutor, AntigravityExecutor

    with sqlite3.connect(
        (data / "workbench.sqlite").resolve().as_uri() + "?mode=ro", uri=True
    ) as db:
        rel, episode_id = db.execute(
            "SELECT relpath,episode_id FROM delivery WHERE id=?", (delivery,)
        ).fetchone()

        def setting(name, default):
            row = db.execute(
                "SELECT value FROM app_setting WHERE key=?", (name,)
            ).fetchone()
            return json.loads(row[0]) if row else default

        slot = selections(db, episode_id, stage)[role]
        provider = slot.get("provider")
        workbench = _workbenches.get((data / "workbench.sqlite").resolve())
        if workbench is not None:
            slot = workbench.active_selection(slot, role)
            provider = slot['provider']
            connection = workbench.run_connection(provider, slot.get('model'), slot.get('effort'))
            return workbench.executors[provider], {**slot, **connection}, connection, data / rel
        if provider == "claude":
            from .connections import retired_selection
            providers = {"codex", "antigravity"}
            providers.update("api:" + row[0] for row in db.execute("SELECT id FROM api_provider"))
            slot = retired_selection(role, setting("executor-defaults", {}), providers)
            provider = slot["provider"]
        if str(provider).startswith('api:'):
            from .executors.chat_api import ChatAPIExecutor
            from .local_credentials import LocalCredentials
            executor = ChatAPIExecutor(data / "workbench.sqlite", provider[4:], LocalCredentials(data))
            connection = setting("connection:"+provider,{})
            return executor, slot, connection, data / rel
        classes = {"codex": CodexExecutor, "antigravity": AntigravityExecutor}
        if provider not in classes:
            raise ValueError("本集所选角色连接未注册")
        executor = classes[provider](setting(provider + "_path", None))
        connection = setting("connection:" + provider, {})
    return executor, slot, connection, data / rel


def script_segments(script, board):
    if script.get("shootingSegments"):
        return script["shootingSegments"]
    # Scene-based scripts acquire their segment boundaries in the adopted storyboard.
    scenes = {scene["id"]: scene for scene in script.get("scenes", [])}
    segments = []
    for segment in board.get("segments", []):
        shots = [shot for shot in board["shots"] if shot["segment"] == segment["id"]]
        origins = []
        for shot in shots:
            origin = shot.get("origin")
            scene = origin.get("scene") if isinstance(origin, dict) else origin
            if scene in scenes and scene not in origins:
                origins.append(scene)
        segments.append(dict(id=segment["id"], action="；".join(shot.get("action", "") for shot in shots),
                             scenes=[scenes[key] for key in origins]))
    return segments


def release_video(data, delivery, segment, out):
    """Decode the adopted third result and preserve the frame evidence used by later shots."""
    from .videoreview import frame_sheets
    from .expertrules import media_item
    state = json.loads((out / "trial.json").read_bytes())
    video = out / "result.mp4"
    digest = file_sha256(video)
    if state.get("status") != "downloaded" or state.get("sha256") != digest:
        raise ValueError("第三份视频与下载回执不符")
    folder = out / "expert"
    receipt = folder / "visual-review.json"
    if receipt.is_file():
        saved = json.loads(receipt.read_bytes())
        if saved.get("effectiveCount") == 3 and saved["evidence"]["sha256"] == digest:
            return saved["visualReview"]
    work = folder / "work"
    work.mkdir(parents=True, exist_ok=True)
    media, times, images = frame_sheets(video, work)
    duration = float(media["format"]["duration"])
    reason = "第三份有效视频按上限采用"
    result = dict(decision="采用", reason=reason, usableStart=0, usableEnd=duration,
                  stateSecond=None, affectedShots=[], localChange="", observations=[],
                  confirmedCarryForward=[], carryForward=[], cutAdvice="")
    media_item(data, delivery, 'package', 'video:'+segment, digest, '12 分段视频 '+segment)
    write_atomic(receipt, canonical(dict(effectiveCount=3, visualReview=result, media=media, frameTimes=times,
                 evidence=dict(sha256=digest, times=times, images=[p.name for p in images]))))
    return result


def review(
    data, delivery, segment, out, continuity=None, source_images=(), future=None
):
    from workbench.videoreview import visual_review, media_verdict, SEGMENT_REVIEW, FRAME_ONLY_VERDICT

    state = json.loads((out / "trial.json").read_bytes())
    if state.get("status") != "downloaded" or file_sha256(
        out / "result.mp4"
    ) != state.get("sha256"):
        raise ValueError("当前试片尚无已核对的视频文件")
    from .expertrules import media_item
    edition = media_item(data, delivery, 'package', 'video:'+segment, state['sha256'], '12 分段视频 '+segment)
    executor, slot, connection, root = episode_expert(data, delivery, "review")
    manifest = json.loads((root / "manifest.json").read_bytes())

    def source(name):
        path = root / "交接来源" / name
        if file_sha256(path) != manifest["files"][path.relative_to(root).as_posix()]:
            raise ValueError("交接稿与采用版本不同")
        return json.loads(path.read_bytes())

    script, board = source("剧本.json"), source("制作方案.json")
    segments = script_segments(script, board)
    from .videochannels import max_images
    episode_path = root / "episode.json"
    episode = json.loads(episode_path.read_bytes()) if episode_path.is_file() else {}
    limit = max_images(episode) if episode else 9
    seg_meta = next((s for s in board.get("segments", []) if s.get("id") == segment), {})
    brief = dict(
        **({"maxImages":limit} if limit!=9 else {}),
        **({"sources":board["generationMap"][segment]} if board.get("generationMap") else {}),
        script=[s for s in segments if s["id"] == segment],
        shots=[
            {
                k: s.get(k)
                for k in ("id", "attention", "action", "reaction", "continuity", "sound")
                if k != "attention" or s.get(k)
            }
            for s in board["shots"]
            if s.get("segment") == segment
        ],
    )
    outcomes = [
        dict(id=s["id"], endState=s["endState"])
        for s in segments if s["id"] != segment and s.get("endState")
    ]
    if outcomes:
        brief["episodeOutcomes"] = outcomes
    if seg_meta.get("purpose"):
        brief["purpose"] = seg_meta["purpose"]
    if seg_meta.get("omit"):
        brief["omit"] = seg_meta["omit"]
    if not brief["shots"]:
        raise ValueError("没有找到本段采用分镜")
    if future:
        # Repeated reference lineups occur throughout a long episode. Keep each
        # slot name and protection flag once while retaining distant carry targets.
        lineups = []
        targets = []
        purposes = {s["id"]: s.get("purpose") for s in board.get("segments", [])}
        for item in segments:
            sid = item["id"]
            if sid not in future:
                continue
            refs = future[sid]["references"]
            if refs not in lineups:
                lineups.append(refs)
            planned = [{k:d[k] for k in ("source","slot","note") if k in d} for d in future[sid]["planned"]]
            targets.append(dict(id=sid, start=item.get("startState"), action=purposes.get(sid) or item.get("action"),
                                pictureSet=lineups.index(refs)+1, planned=planned,
                                **({"maxImages": future[sid]["maxImages"]} if "maxImages" in future[sid] else {})))
        brief["future"] = targets
        brief["pictureSets"] = lineups
    if continuity:
        brief["continuity"] = continuity
    result = visual_review(
        out / "result.mp4",
        out / "expert",
        executor,
        slot,
        connection,
        brief,
        source_images,
        receipt_name="independent-review.json",
    )
    opinion = result["visualReview"]
    options = ["采用", "采用并附剪点"]
    if (opinion.get("affectedShots") and opinion.get("localChange", "").strip()) or opinion["usableEnd"] <= opinion["usableStart"]:
        options.append("局部返工")
    duration = float((result.get("media") or {}).get("format", {}).get("duration") or 0)
    rework_round = None
    if out.name.startswith("round-") and out.name.removeprefix("round-").isdigit():
        rework_round = int(out.name.removeprefix("round-"))
    expert_executor, expert_slot, _, _ = episode_expert(data, delivery, "expert")
    work_frames = sorted(
        (out / "expert/work").glob("frames-*.jpg"),
        key=lambda p: int(p.stem.split("-")[-1]),
    ) if supports_images(expert_executor, expert_slot.get("model")) else []
    from . import reviewinputs, reworkwindows
    submitted = reviewinputs.prompt_from_receipt(state)
    windows = [s for s in board["shots"] if s.get("segment") == segment]
    refs, reference_images = reviewinputs.references(
        root, manifest, episode, state, submitted, continuity, source_images, bool(work_frames))
    expert_images = [*reference_images, *source_images, *work_frames] if work_frames else []
    decision_payload = dict(
        segment=segment,
        version=state["sha256"],
        duration=duration or None,
        reworkRound=rework_round,
        remainingReworks=max(0, 2 - rework_round) if rework_round is not None else None,
        **({"sources":brief["sources"]} if brief.get("sources") else {}),
        shots=reviewinputs.window_index(submitted, windows),
        submittedPrompt=submitted or None,
        submittedReferences=refs,
        previousTakes=reviewinputs.history(out, rework_round, submitted) if submitted else [],
        review=json.loads(canonical(opinion)),
    )
    if edition:
        decision_payload["currentResult"] = edition
    if outcomes:
        decision_payload["episodeOutcomes"] = outcomes
    if brief.get("purpose"):
        decision_payload["purpose"] = brief["purpose"]
    if brief.get("omit"):
        decision_payload["omit"] = brief["omit"]
    if brief.get("continuity"):
        decision_payload["continuity"] = brief["continuity"]
    if brief.get("future"):
        decision_payload["future"] = brief["future"]
        decision_payload["pictureSets"] = brief["pictureSets"]
    round_note = (
        f"当前为本段{'首发' if rework_round == 0 else f'第 {rework_round} 次返工'}（每段最多返工 2 次，剩余 {max(0, 2 - rework_round)} 次返工名额）。"
        if rework_round is not None
        else ""
    )
    duration_note = f"原片总时长 {duration} 秒。" if duration > 0 else ""
    comparison = (
        "以本轮真正提交的 submittedPrompt 和 submittedReferences 为准，逐一对照本段实拍结果。"
        "按 shots 的 window 填返工镜号，promptShot 是对应的提示词镜号。"
        "前序材料只用于理解因果、承接和已锁定要求，不重新评判上游，不把提示词当成画面证据。"
        "结合 previousTakes 中上次失败的改法和这次实拍结果，判断哪些问题仍存在。"
        "如需返工，在 promptQuote 逐字摘录出问题的实投原句（漏写时引相关窗口原句），"
        + reworkwindows.GUIDANCE +
        "在 reason 指出对应画面时间、可见偏差和影响，likelyCause 写可能原因，不确定时明说。"
        "区分原句漏写、歧义、参考冲突和已写清却未拍出。在 localChange 写具体替换动作，"
        "strategy 解释为什么比原写法更容易拍清。已失败的写法不能只加长、加强语气或重复。"
        "采用时 promptQuote、likelyCause、strategy 均填空字符串。"
        if submitted else
        "本轮实投提示词未留存，不能把其他稿件当实投原句或推断写法，仅依据现有画面证据判断。"
    )
    decision_prompt = (
        "你是本集视频审片的最终拍板专家。" + FRAME_ONLY_VERDICT + SEGMENT_REVIEW +
        comparison + "附件编号从 1 开始，参考素材没有附件仅能核对登记信息。"
        + (f"前 {len(reference_images)} 张为实投参考图，接着 {len(source_images)} 张为来源段采样，最后 {len(work_frames)} 张才是本段画面。"
           if expert_images else "未附画面，仅依据独审的可见观察，不声称亲眼看到。")
        + "独立权衡并决定采用、采用并附剪点，还是局部返工。"
        "独立评审仅提供风险参考，你有权直接否定独立评审的「局部返工」或「关键承接失败」结论，拒绝返工并改判采用。"
        + round_note + duration_note +
        "重要制作代价：H3 每次返工都会整段重新抽卡生成（不是片场单补一个特写），既消耗返工名额，又极易把本版已经拍好的镜头抽坏或造成回退。"
        "独审若只指出某个呼应没拍清，须独立判断整集的核心因果是否真的受损。"
        "只要本版主因果成立、观众能看懂，且独审挑出的主要是次要道具动作、分镜允许省略的过程、AI 生成难以同时完美兑现的微观物理细节，或精剪可以通过剪点与下段承接化解的问题，"
        "就应果断拒绝返工，选「采用」或「采用并附剪点」，将瑕疵写成给精剪的备注（cutAdvice），并在 usableStart / usableEnd 填你认定的实际可用时段（保留全段可填 0 和原片总时长）。"
        "只有观众会看错核心事件、主转折缺失或前后接不上，且剪辑无法挽救、重抽收益明显大于风险时，才判「局部返工」。"
        "判局部返工时，必须在 reason 里说清观众会看错哪件事或哪处确实接不上、为何剪辑保不住，在 affectedShots 填最终确需返工的镜号（从1起，可比独审收窄）或设 useIndependentShots=true 沿用独审范围，在 localChange 写仅针对这些镜头的具体改法（剪点字段可省略）。"
        "若决定采用或采用并附剪点，affectedShots、useIndependentShots 与 localChange 可省略；若要覆盖独审的可用时段则填 usableStart 和 usableEnd，沿用独审区间可省略或填 null。"
        + json.dumps(decision_payload, ensure_ascii=False)
    )
    if state.get("binding", {}).get("protocol") == "fal-queue":
        decision_prompt = decision_prompt.replace("H3 每次返工", "HappyWan 每次返工", 1)
    video_decision_schema = dict(
        type="object",
        properties=dict(
            action={"enum": options},
            reason={"type": "string", "minLength": 1},
            reworkBasis={"enum": ["visual", "audio", "none"]},
            affectedShots={"type": "array", "items": {"type": "integer"}},
            useIndependentShots={"type": ["boolean", "null"]},
            localChange={"type": "string"},
            usableStart={"type": ["number", "null"]},
            usableEnd={"type": ["number", "null"]},
            cutAdvice={"type": "string"},
        ),
        required=["action", "reason"],
        additionalProperties=False,
    )
    diagnosis_fields = ("promptQuote", "likelyCause", "strategy")
    if submitted:
        video_decision_schema["properties"].update({k:{"type":"string"} for k in diagnosis_fields})
        video_decision_schema["properties"]["windowQuotes"] = reworkwindows.quote_schema(range(1, len(windows)+1))
    if future or opinion.get("carryForward"):
        decision_prompt += (
            "\n独审 carryForward 只是后段补图建议，逐条由你裁决，可保留、收窄或拒绝。"
            "只在后段实际引用和用途确实需要时保留；不要因同一道具或同一场景就传播引用。"
            "confirmedCarryForward 只填写最终同意的建议，全部拒绝可省略或填 []。"
            "target 只能取 future 中目标，slot 保留必要图位，seconds 须在你最终采用的可用时间内。"
            "不改已派发段，不重拍已采用段；本段决定返工时可省略或填 []。"
        )
        fields = dict(target={"type": "string"}, slot={"type": "integer"},
                      seconds={"type": "number"}, note={"type": "string", "minLength": 1})
        video_decision_schema["properties"]["confirmedCarryForward"] = dict(type="array", items=dict(
            type="object", properties=fields, required=list(fields), additionalProperties=False))
    verdict = media_verdict(
        data,
        delivery,
        "expert",
        "video_decision",
        out / "expert",
        decision_prompt,
        video_decision_schema,
        images=expert_images,
    )
    # Reviewers currently only receive images. A model cannot certify that it
    # heard dialogue by reporting a stream, a waveform, or a mouth movement.
    has_dialogue = any(s.get("dialogueCues") or s.get("dialogue") for s in board["shots"]
                       if s.get("segment") == segment) or any(s.get("dialogue") for s in brief["script"])

    def unsupported_rework(decision):
        if decision["action"] != "局部返工":
            return False
        basis = decision.get("reworkBasis")
        if basis in ("audio", "none") or (not basis and has_dialogue):
            return True
        # Also reject an explicit contradiction in the requested change, including
        # older receipts without reworkBasis. Preserve ordinary visual corrections.
        change = decision.get("localChange", "").strip() or opinion.get("localChange", "")
        claim = decision["reason"] + " " + change
        return any(t in claim for t in ("漏词", "缺失原声", "原声缺失", "补回原声", "嘴型判断", "口型判断",
                                         "漏说台词", "漏掉台词", "对白缺失", "缺少对白", "漏掉对白"))

    def correction_reason(decision):
        if unsupported_rework(decision):
            return "原声未核实，缺少可执行的画面返工依据。不能沿用独审中依据声音作出的改法"
        if submitted and decision["action"] == "局部返工":
            if not all(decision.get(k, "").strip() for k in (*diagnosis_fields, "localChange")):
                return "缺少实投原句、可能原因、具体改法或改法依据，请对照本轮实投词补齐"
            if decision["promptQuote"].strip() not in submitted:
                return "引用与本轮实投原句不符，须逐字摘录对应原文"
            selected = decision.get("affectedShots") or (
                opinion.get("affectedShots") if decision.get("useIndependentShots") else [])
            try:
                reworkwindows.evidence(submitted, windows, list(dict.fromkeys(selected or [])), decision)
            except ValueError as exc:
                return str(exc)
        return ""

    problem = correction_reason(verdict["result"])
    if problem:
        # Correct only the invalid expert decision. Keep the initial receipt and
        # reuse the correction on resume even when neither can authorize a reshoot.
        correction = decision_prompt + "\n仅补正本次裁决。" + problem + "。请基于可见事实重新裁决。前次答复：" + json.dumps(verdict["result"], ensure_ascii=False, sort_keys=True)
        verdict = media_verdict(data, delivery, "expert", "video_decision", out / "expert" / "evidence-correction",
                                correction, video_decision_schema, images=expert_images)
        problem = correction_reason(verdict["result"])
        if problem:
            raise ValueError(problem + "，已保留原片和审片结果，未派重拍")
    v = verdict["result"]
    chosen = dict(opinion, decision=v["action"], reason=v["reason"])
    # Preserve the independent opinion in its own receipt; only the expert list executes.
    chosen["confirmedCarryForward"] = v.get("confirmedCarryForward", []) if v["action"] != "局部返工" else []
    chosen["carryForward"] = chosen["confirmedCarryForward"]
    if chosen["decision"] == "局部返工":
        if submitted:
            chosen["diagnosis"] = {k:v[k] for k in diagnosis_fields}
            if v.get("windowQuotes"):
                chosen["diagnosis"]["windowQuotes"] = v["windowQuotes"]
        shots_n = len(brief["shots"])
        raw_shots = v.get("affectedShots")
        if raw_shots:
            chosen_shots = list(dict.fromkeys(raw_shots))
            if any(not (1 <= n <= shots_n) for n in chosen_shots):
                raise ValueError(f"专家指定的返工镜号超出范围（本段共 {shots_n} 镜）")
        elif v.get("useIndependentShots") is True:
            chosen_shots = list(opinion.get("affectedShots") or [])
        else:
            raise ValueError("专家决定局部返工时须在 affectedShots 明确指定返工镜号，或设置 useIndependentShots=true 沿用独审范围")
        if not chosen_shots:
            raise ValueError("专家决定局部返工时缺少返工镜号")
        expert_change = (v.get("localChange") or "").strip()
        if not expert_change:
            if chosen_shots == list(opinion.get("affectedShots") or []) and (opinion.get("localChange") or "").strip():
                expert_change = opinion["localChange"].strip()
            else:
                expert_change = v["reason"].strip()
        chosen["affectedShots"] = chosen_shots
        chosen["localChange"] = " ".join(f"[Shot {n}]" for n in chosen_shots) + " " + expert_change
    else:
        u_start, u_end = v.get("usableStart"), v.get("usableEnd")
        if u_start is not None or u_end is not None:
            start = float(0 if u_start is None else u_start)
            end = float(duration if (u_end is None and duration > 0) else (u_end if u_end is not None else chosen.get("usableEnd", 0)))
            if duration > 0:
                labelled_end = float(f"{duration:.3f}")
                if end == labelled_end and end > duration:
                    end = duration
                if not (0 <= start < end <= duration):
                    raise ValueError(f"专家指定的可用区间 {start}–{end} 秒无效，实际素材范围为 0–{duration} 秒")
            elif not (0 <= start < end):
                raise ValueError(f"专家指定的可用区间 {start}–{end} 秒无效")
            chosen["usableStart"] = start
            chosen["usableEnd"] = end
        elif chosen.get("usableEnd", 0) <= chosen.get("usableStart", 0) and duration > 0:
            chosen["usableStart"] = 0
            chosen["usableEnd"] = duration
        if (v.get("cutAdvice") or "").strip():
            chosen["cutAdvice"] = v["cutAdvice"].strip()
        if chosen.get("join") == "关键承接失败":
            chosen["join"] = "调整剪点可用" if chosen["decision"] == "采用并附剪点" else "可直接剪"
        if "affectedShots" in chosen:
            chosen["affectedShots"] = []
        chosen["localChange"] = ""
        if (
            chosen.get("stateSecond") is not None
            and not chosen["usableStart"] <= chosen["stateSecond"] <= chosen["usableEnd"]
        ):
            chosen["stateSecond"] = None
    final = dict(result, visualReview=chosen, independentReview=opinion, expertDecision=verdict, audioReview="原声未核实")
    write_atomic(out/"expert/visual-review.json",canonical(final))
    return final


class CloudCapacity(Exception):
    """Provider has explicitly declined admission without creating a task."""


VIDEO_QUERY_MESSAGES = {
    "cancelled": "视频生成已取消（原任务查询返回 807）",
    "timed_out": VIDEO_WAIT_MESSAGE,
}


def video_query_status(receipt):
    status = receipt.get("status")
    if (status == "query_error" and receipt.get("task") and str(receipt.get("code")) == "807"
            and receipt.get("binding", {}).get("protocol") != "fal-queue"):
        return "cancelled"
    return status


def _record_video_outcome(out, state, clock, status, when, code=None):
    # Record the decision with its original task before changing the display clock.
    # The clock can then be restored if a restart occurs between the two writes.
    if state.get("status") != status or "outcomeAt" not in state:
        state.update(status=status, outcomeAt=when, message=VIDEO_QUERY_MESSAGES[status])
        if status == "cancelled" and state.get("binding", {}).get("protocol") == "fal-queue":
            state["message"] = "视频服务已取消原任务"
        if code is not None:
            state["code"] = code
        write_atomic(out / "trial.json", canonical(state))
    task = str(state["task"])
    if clock.get("task") != task:
        clock = {"task": task}
        if state.get("submittedAt") is not None:
            clock.update(startedAt=state["submittedAt"], observedOnly=False)
    values = dict(endedAt=state["outcomeAt"], generationStatus=status,
                  failures=0, nextCheck=0, retryMessage="")
    if any(clock.get(k) != v for k, v in values.items()):
        write_atomic(out / "cloud-task.json", canonical(dict(clock, **values)))


def reconcile_waiting_video(out):
    """Classify a parked accepted video from its receipts without contacting H3."""
    receipt = out / "trial.json"
    if not receipt.is_file():
        return None
    state = json.loads(receipt.read_bytes())
    status = video_query_status(state)
    if not state.get("task") or status not in ("submitted", "query_error", "cancelled", "timed_out"):
        return None
    clock = timing(out)
    if status in VIDEO_QUERY_MESSAGES:
        when = state.get("outcomeAt", receipt.stat().st_mtime)
        _record_video_outcome(out, state, clock, status, when, "807" if status == "cancelled" else None)
        return status
    matching_clock = clock if clock.get("task") == str(state["task"]) else {}
    if matching_clock.get("phase") == "下载" or (
        matching_clock.get("endedAt") and matching_clock.get("generationStatus") != "timed_out"
    ):
        return None
    started = matching_clock.get("startedAt", state.get("submittedAt"))
    if started is None and status == "submitted":
        started = receipt.stat().st_mtime
        state["submittedAt"] = started
    if started is None or time.time() < started + VIDEO_GENERATION_TIMEOUT:
        return None
    _record_video_outcome(out, state, clock, "timed_out", started + VIDEO_GENERATION_TIMEOUT)
    return "timed_out"


def reset_failed(out, *, manual=False):
    receipt = out/"trial.json"
    state = json.loads(receipt.read_bytes())
    if video_query_status(state) not in ("cloud_failed","rejected","cancelled"):
        raise ValueError("只有云端明确失败的任务能重新提交")
    archive = out/"failed-submission.json"
    if archive.is_file():
        # Separate attempts can produce byte-identical rejections without a task id.
        archive = out / f"failed-submission-{time.time_ns()}.json"
    write_atomic(archive, canonical(state))
    state.update(task=None, status="retry_ready")
    if manual and state.get("parameterError") and state.get("binding", {}).get("protocol") == "fal-queue":
        state["manualResubmit"] = True
    write_atomic(receipt, canonical(state))


def generate(
    data,
    delivery,
    segment,
    out,
    account,
    *,
    workflow,
    submit=True,
    probe_empty=True,
    prepared=None,
    stop=None,
    workbench_video=False,
):
    seg, assets, inputs = prepared or load_segment(data, delivery, segment)
    profile = seg.get("videoProfile") or {}
    if account.get("channel"):
        from . import falvideo
        return falvideo.generate(data, delivery, segment, out, account, (seg, assets, inputs), stop, submit)
    if profile.get("maxChars") and len(seg["prompt"]) > profile["maxChars"]:
        raise ValueError("本轮实投正文超过提示词方案的字符上限")
    if profile.get("format") == "happywan":
        from .videochannels import H3
        duration = seg["params"]["duration"]
        if not 5 <= duration <= H3["maxSeconds"] or int(duration) != duration:
            raise ValueError("H3 视频通道仅支持 5–15 秒整数")
        if len(seg["refs"]) > H3["maxTotal"] or any(
            sum(assets[r["assetId"]]["kind"]==kind for r in seg["refs"]) > H3[field]
            for kind,field in (("image","maxImages"),("video","maxVideos"),("audio","maxAudios"))
        ):
            raise ValueError("参考数量超出 H3 视频通道限制")
    key, site = account["key"], account["site"]
    receipt = out / "trial.json"
    saved = json.loads(receipt.read_bytes()) if receipt.exists() else None
    if saved is not None:
        workflow = saved["binding"]["workflow"]
    binding = dict(
        site=site,
        workflow=workflow,
        keyFingerprint=sha256_bytes(key.encode())[:16],
        delivery=delivery,
        segment=segment,
        inputHash=sha256_bytes(canonical([seg, assets])),
    )
    state = (
        saved
        if saved is not None
        else dict(binding=binding, files={}, seed=seg["params"]["seed"])
    )
    if saved and not saved.get("task") and saved.get("status") in ("retry_ready", "capacity", "uploading"):
        old_binding = dict(saved["binding"])
        old_text = next((n["fieldValue"] for n in saved.get("nodeInfoList", [])
                         if n["nodeId"] == "263" and n["fieldName"] == "text"), None)
        if old_text is not None and saved["status"] in ("retry_ready", "capacity"):
            old_hash = sha256_bytes(canonical([dict(seg, prompt=old_text), assets]))
            if old_binding["inputHash"] == old_hash:
                old_binding["inputHash"] = binding["inputHash"]
        # Only a known unsent/declined request can move accounts. Upload handles belong to the old key.
        changed_key = (old_binding["site"], old_binding["keyFingerprint"]) != (site, binding["keyFingerprint"])
        if changed_key:
            old_binding.update(site=site, keyFingerprint=binding["keyFingerprint"])
        if old_binding == binding:
            state = dict(binding=binding, files={}, seed=saved["seed"]) if changed_key else dict(saved, binding=binding)
    if state["binding"] != binding:
        raise ValueError("本次配置或采用稿与已有试片不同，请先核对原任务")

    def save():
        write_atomic(receipt, canonical(state))

    if state["seed"] is None:
        state["seed"] = secrets.randbelow(2**50)
    with httpx.Client(timeout=120) as client:
        hub = RunningHub(client, site, key)
        new_task = not state.get("task")
        if new_task:
            if state.get("status") not in (None, "uploading", "capacity", "retry_ready"):
                raise ValueError("此前已提交，请核对原任务；不会自动重提")
            step("工作台正在核对 H3 素材和参数")
            graph = hub.graph(workflow)
            instance = account.get("instance") or seg["params"]["instanceType"]

            def compile_nodes(files):
                return overrides(
                    graph,
                    seg,
                    assets,
                    files,
                    state["seed"],
                    probe_empty=probe_empty,
                )

            preview = compile_nodes({aid: "<待上传>" for aid in assets})
            print(
                "在线参数已核对，参考数",
                len(assets),
                "待验证的空参考位",
                sum(n["fieldValue"] is None for n in preview),
                flush=True,
            )
            if not submit:
                return
            for aid, a in assets.items():
                if aid not in state["files"]:
                    step("工作台正在上传参考素材")
                    state["status"] = "uploading"
                    save()
                    try:
                        uploaded = hub.upload(a["name"], inputs[a["path"]])
                    except httpx.TransportError as exc:
                        raise UploadRetryPending("参考素材上传连接超时或中断，保留已上传素材") from exc
                    except httpx.HTTPStatusError as exc:
                        code = exc.response.status_code
                        if code not in (408, 425, 429) and not 500 <= code < 600:
                            raise
                        raise UploadRetryPending(f"参考素材上传暂不可用（HTTP {code}），保留已上传素材") from exc
                    state["files"][aid] = uploaded
                    save()
            nodes = compile_nodes(state["files"])
            step("正在向 H3 提交，本轮接单待确认")
            state.update(status="submitting", nodeInfoList=nodes, instanceType=instance)
            save()
            result = hub.submit(workflow, nodes, instance)
            reply = result.get("data") or {}
            state.update(
                task=reply.get("taskId") if isinstance(reply, dict) else None,
                code=result.get("code"),
            )
            if not state["task"]:
                if str(state["code"]) in ("415", "421"):
                    state["status"] = "capacity"
                    save()
                    raise CloudCapacity("云端名额已满")
                state.update(
                    status="rejected"
                    if str(state["code"]) not in ("0", "None")
                    else "submitting",
                    message=str(result.get("msg", "")).replace(key, "[hidden]")[:400],
                )
                save()
                raise ValueError(f"云端未返回任务号，{state.get('code')} {state.get('message')}")
            state["status"] = "submitted"
            if workbench_video:
                state["submittedAt"] = time.time()
                for field in ("outcomeAt", "message", "error"):
                    state.pop(field, None)
            save()
        return _receive_submitted(hub, key, out, state, stop, workbench_video)


def receive_existing(delivery, segment, out, account, stop):
    """Receive the frozen remote task without preparing or submitting any work."""
    state = json.loads((out/'trial.json').read_bytes())
    binding = state['binding']
    if not state.get('task') or (binding['delivery'], binding['segment'], binding['site'], binding['keyFingerprint']) != (
            delivery, segment, account['site'], sha256_bytes(account['key'].encode())[:16]):
        raise ValueError('已提交任务与当前交付、分段或账号不符')
    with httpx.Client(timeout=120) as client:
        if binding.get("protocol") == "fal-queue":
            from .falvideo import FalQueue
            return _receive_submitted(FalQueue(client, account["key"], state), account["key"], out, state,
                                      stop, workbench_video=True)
        return _receive_submitted(RunningHub(client,account['site'],account['key']),account['key'],out,state,stop,
                                  workbench_video=True)


def _receive_submitted(hub,key,out,state,stop,workbench_video=False):
    receipt = out/'trial.json'
    if (
        state["status"] == "downloaded"
        and (out / "result.mp4").is_file()
        and file_sha256(out / "result.mp4") == state["sha256"]
    ):
        return
    if workbench_video and video_query_status(state) == "cancelled":
        reconcile_waiting_video(out)
        raise ValueError(VIDEO_QUERY_MESSAGES["cancelled"])
    print("云端任务", state["task"], flush=True)
    pending = out / "result.partial"
    submitted_at = state.get("submittedAt")
    if submitted_at is None and state.get("status") == "submitted":
        submitted_at = receipt.stat().st_mtime
    if workbench_video and state["status"] == "timed_out":
        # An explicit recovery checks the same task. A subsequent download/validation
        # error belongs to that operation, not to the previous local timeout.
        state["status"] = "submitted"
        state.pop("outcomeAt", None)
        state.pop("message", None)
        write_atomic(receipt, canonical(state))
    try:
        is_fal = state.get("binding", {}).get("protocol") == "fal-queue"
        result = fetch_output(hub, state["task"], pending, "video" if is_fal else "214", file_type="mp4",
                              submitted_at=submitted_at, stop=stop,
                              generation_timeout=VIDEO_GENERATION_TIMEOUT if workbench_video else None)
    except GenerationTimedOut as exc:
        _record_video_outcome(out, state, timing(out), "timed_out", exc.deadline, exc.query_code)
        raise ValueError(VIDEO_QUERY_MESSAGES["timed_out"]) from exc
    code = str(result.get("code"))
    if workbench_video and is_fal and code == "CANCELLED":
        _record_video_outcome(out, state, timing(out), "cancelled", time.time(), code)
        raise ValueError(state["message"])
    if workbench_video and not is_fal and code == "807":
        _record_video_outcome(out, state, timing(out), "cancelled", time.time(), code)
        raise ValueError(VIDEO_QUERY_MESSAGES["cancelled"])
    if code != "0":
        state.update(
            status="cloud_failed" if code == ("FAILED" if is_fal else "805") else "query_error", code=code
        )
        if is_fal and code == "FAILED":
            state.update(parameterError=bool(result.get("parameterError")),
                         message=result.get("message") or "平台未提供具体原因")
            write_atomic(receipt, canonical(state))
            raise ValueError("视频生成失败（FAILED）：" + state["message"])
        reason = result.get("data") or {}
        if isinstance(reason, dict):
            detail = reason.get("failedReason", {})
            if isinstance(detail, str):
                try:
                    detail = json.loads(detail)
                except ValueError:
                    detail = {"exception_message": detail}
            if isinstance(detail, dict):
                state["error"] = {
                    k: str(detail[k]).replace(key, "[hidden]")[:500]
                    for k in (
                        "node_id",
                        "node_name",
                        "exception_type",
                        "exception_message",
                    )
                    if k in detail
                }
        write_atomic(receipt, canonical(state))
        raise ValueError(f"查询返回 {code} {state.get('error','')}")
    info = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,width,height",
                "-of",
                "json",
                str(pending),
            ]
        )
    )
    if float(info["format"].get("duration") or 0) <= 0 or not any(s["codec_type"] == "video" for s in info["streams"]):
        raise ValueError("缺少视频轨")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(pending),
                    "-map", "0:v:0", "-f", "null", "-"], check=True, timeout=90, capture_output=True)
    if is_fal:
        info["hasAudio"] = any(s["codec_type"] == "audio" for s in info["streams"])
        info["requestedAudio"] = state["params"]["audio"]
        info["requestedDuration"] = state["params"]["duration"]
    dest = out / "result.mp4"
    pending.replace(dest)
    if workbench_video:
        state["code"] = code
    state.update(status="downloaded", media=info, sha256=file_sha256(dest))
    write_atomic(receipt, canonical(state))
    print("已取回", dest, info, flush=True)
    return


def _bind_windows(data, delivery, segment, prompt, bindings):
    """Resolve the approved board IDs against playback order, not image order."""
    from . import videoplan, h3rework, reworkwindows
    if not any(b.get("shots") for b in bindings):
        return
    _, read = videoplan.material(data, delivery)
    board = [s for s in read("交接来源/制作方案.json")["shots"] if s.get("segment") == segment]
    spans = {(a, b): i for i, (_, a, b) in enumerate(h3rework.frame_windows(prompt), 1)}
    ranges = reworkwindows.ranges(prompt, board)
    targets = {s["id"]: spans[tuple(ranges[i])] for i, s in enumerate(board, 1)}
    for binding in bindings:
        if binding.get("shots"):
            if not set(binding["shots"]) <= targets.keys():
                raise ValueError("承接决定指向本段以外的分镜")
            binding["targetWindows"] = sorted({targets[s] for s in binding["shots"]})


def prepare(data, delivery, segment, dependencies, accepted, out, changes=()):
    """Replace a single numbered image in place, pinning the exact reviewed source."""
    from .videoreview import state_frame, pick_source_time

    seg, assets, inputs = load_segment(data, delivery, segment)
    receipt = out / "trial.json"
    saved = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
    images = [r for r in seg["refs"] if assets[r["assetId"]]["kind"] == "image"]
    original_count = len(images)
    from .videochannels import max_images
    profile = seg.get("videoProfile") or {}
    happywan = profile.get("format") == "happywan"
    layout = profile.get("outputTemplate") or {}
    frame_format = (dict(frameTemplate=layout["frame"], cueTemplate=layout["cue"])
                    if "frame" in layout else {})
    image_limit = min(max_images(seg), profile.get("maxTotal", 70 if happywan else 12) - len(seg["refs"]) + original_count)
    frame_paths = {}
    bindings = []
    skipped = []
    missing_required = []

    def missing(dep, reason):
        item = dict(source=dep["source"], slot=dep["slot"], note=dep["note"], reason=reason)
        item.update({k: dep[k] for k in ("shots", "insufficient", "impact") if k in dep})
        skipped.append(item)
        if dep.get("required"):
            missing_required.append(item)

    dependencies = sorted(dependencies, key=lambda d: d["slot"])
    for dep in dependencies:
        src = accepted[dep["source"]]
        media = src / "result.mp4"
        report = json.loads((src / "expert/visual-review.json").read_bytes())
        result = report["visualReview"]
        if report["evidence"]["sha256"] != file_sha256(media):
            raise ValueError("承接来源与采用视频不一致")
        if result["usableEnd"] <= result["usableStart"]:
            missing(dep, "来源已出片，可用区间内没有可取的帧")
            continue
        seconds = dep["seconds"]
        if seconds is None:
            seconds = pick_source_time(data, delivery, src, report, dep["note"],
                                       f"专家正在为图 {dep['slot']} 从 {dep['source']} 选承接帧")
            if seconds is None:
                # A planned reference is provisional until a visible state is found.
                missing(dep, "来源原片未辨清所需状态")
                continue
        if not result["usableStart"] <= seconds <= result["usableEnd"]:
            raise ValueError("来源帧超出本段审定的可用区间")
        step(f"工作台正在取 {dep['source']} 第 {seconds:g} 秒的承接帧")
        frame = state_frame(media, src, seconds, result["usableStart"], result["usableEnd"])
        if frame is None:
            missing(dep, "采用区间内没有可提取的原帧")
            continue
        slot = dep["slot"]
        if slot > original_count:
            slot -= sum(s["slot"] > original_count for s in skipped)
        if slot == len(images) + 1 and slot <= image_limit:
            # An earlier optional append may have no usable frame. Number only actual images.
            ref = {"label": f"Image {slot}" if happywan else f"图片{slot}"}
            seg["refs"].append(ref)
            images.append(ref)
            old = {"name": ""}
        elif 1 <= slot <= len(images):
            ref = images[slot - 1]
            old = assets.pop(ref["assetId"])
            if old.get("fixedRole"):
                raise ValueError("角色身份参考必须保留")
        else:
            raise ValueError("请替换已有图或追加到下一个可用图位")
        raw = (src / frame["file"]).read_bytes()
        aid = frame["imageHash"]
        asset = dict(
            id=aid,
            name=frame["file"],
            path="states/" + aid + ".png",
            kind="image",
            sha256=aid,
        )
        assets[aid] = asset
        ref["assetId"] = aid
        inputs[asset["path"]] = raw
        frame_paths[slot] = src / frame["file"]
        note = dep["note"].strip()
        bindings.append(
            dict(
                source=dep["source"],
                slot=slot,
                **({"plannedSlot": dep["slot"]} if slot != dep["slot"] else {}),
                **({"format": "happywan", "label": ref["label"]} if happywan else {}),
                **frame_format,
                replaced=old["name"],
                sourceHash=frame["sourceHash"],
                imageHash=aid,
                seconds=frame["seconds"],
                note=note,
            )
        )
    from .h3rework import compile_revision, confirmed_rework, submitted_prompt, sync_replaced_refs
    if saved.get("task") or saved.get("status") in ("submitting","rejected"):
        seg["prompt"] = submitted_prompt(saved)
        # Preserve the evidence used for review, including older receipts which
        # predate target windows. Never infer new targets for an accepted task.
        ledger = out / "bindings.json"
        if ledger.is_file():
            prior = json.loads(ledger.read_bytes()).get("bindings", [])
            if bindings == [{k: v for k, v in b.items() if k not in ("shots", "targetWindows")}
                            for b in prior]:
                bindings = prior
    elif out.name.startswith("round-") and int(out.name.removeprefix("round-")) > 0:
        seg["prompt"] = confirmed_rework(data, delivery, segment, out, changes[-1] if changes else "", bindings, frame_paths=frame_paths)
    else:
        if bindings:
            planned = {dep["slot"]: dep.get("shots") for dep in dependencies}
            for binding in bindings:
                shots = planned[binding.get("plannedSlot", binding["slot"])]
                if shots:
                    binding["shots"] = shots
            _bind_windows(data, delivery, segment, seg["prompt"], bindings)
            seg["prompt"] = compile_revision(data, delivery, seg["prompt"], [], bindings, out.parent, frame_paths=frame_paths)
        if missing_required:
            from .videojoin import resolve_missing
            seg["prompt"] = resolve_missing(data, delivery, segment, out, seg["prompt"], missing_required, accepted,
                                            bindings, frame_paths)
        elif bindings:
            seg["prompt"] = sync_replaced_refs(seg["prompt"], bindings)
    out.mkdir(parents=True, exist_ok=True)
    write_atomic(
        out / "bindings.json", canonical(dict(bindings=bindings, skipped=skipped, changes=list(changes)))
    )
    return (seg, assets, inputs), bindings
