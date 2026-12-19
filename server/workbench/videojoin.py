"""Let the episode expert resolve unavailable required continuity frames locally."""
import json

from .storage import canonical, file_sha256, sha256_bytes, write_atomic


def _retained_prompt(record, prompt, bindings, windows):
    """Check both review feedback and a completed repair before reusing either."""
    from . import h3rework, reworkwindows, videoformats

    if not record:
        return h3rework.sync_replaced_refs(prompt, bindings)
    draft = h3rework.sync_replaced_refs(record["candidate"] if "candidate" in record else record["prompt"], bindings)
    h3rework.check_frame_locations(prompt, draft, bindings)
    # Newly written drafts have already passed the writer's scoped edit checks.
    # Keep that result bound to its decision and narrower follow-up assignment.
    checked = record.get("checkedDraft")
    if checked and checked != _draft_key(record):
        raise ValueError("留存承接补修稿与点名范围或校验时的内容不一致")
    decision = record.get("decision")
    if not decision:
        return draft
    source = h3rework.sync_replaced_refs(prompt, bindings, detach=record.get("detach", ()))
    if decision["action"] == "沿用本段输入":
        if draft != source:
            raise ValueError("沿用本段输入的留存稿不能改稿")
        return draft
    allowed = decision["shots"]
    if not set(record.get("repairWindows", [])) <= set(allowed):
        raise ValueError("退回补修的窗口超出本轮点名范围")
    if source.startswith(videoformats.HAPPY_HEADER):
        videoformats.check_window_edits(source, draft, windows, allowed)
    elif decision.get("windowQuotes"):
        quotes = reworkwindows.evidence(source, windows, allowed, decision)
        reworkwindows.verify_candidate(source, draft, windows, quotes, record.get("candidateQuotes", []))
    elif not checked:
        # Older decisions only identify shots. Validate every known boundary.
        mapping = h3rework.shot_window_mapping(source, windows)
        changed = {mapping[i] for i in allowed}
        old, new = h3rework.shot_ranges(source), h3rework.shot_ranges(draft)
        if old.keys() != new.keys() or any(source[slice(*old[i])] != draft[slice(*new[i])]
                                           for i in old.keys() - changed):
            raise ValueError("留存承接补修稿改动了未点名镜头")
    return draft


def _draft_key(record):
    return sha256_bytes(canonical([record.get(k) for k in (
        "decision", "candidate", "prompt", "repairWindows", "candidateQuotes", "detach", "attempt", "reason")]))


def resolve_missing(data, delivery, segment, out, prompt, missing, sources, bindings=(), frame_paths=None):
    from . import h3rework, videoplan, videosegment, reworkwindows, videoformats
    from .executors.base import supports_images
    from .videoreview import MediaCallError, decision_schema, media_verdict

    slots, read = videoplan.material(data, delivery)
    board = read("交接来源/制作方案.json")
    windows = [s for s in board["shots"] if s.get("segment") == segment]
    script = videosegment.script_segments(read("交接来源/剧本.json"), board)
    actual, images = {}, []
    executor, selection, _, _ = videosegment.episode_expert(data, delivery)
    for sid in dict.fromkeys(d["source"] for d in missing):
        folder = sources[sid]
        report = json.loads((folder / "expert/visual-review.json").read_bytes())
        actual[sid] = dict(video=file_sha256(folder / "result.mp4"), review=report["visualReview"])
        if supports_images(executor, selection.get("model")):
            images.extend(sorted((folder / "expert/work").glob("frames-*.jpg")))
    references = list(slots[segment])
    for binding in bindings:
        reference = dict(source=binding["source"], seconds=binding["seconds"], purpose=binding["note"],
                         imageHash=binding["imageHash"])
        if binding["slot"] <= len(references):
            references[binding["slot"]-1] = reference
        else:
            references.append(reference)
    if supports_images(executor, selection.get("model")):
        images.extend((frame_paths or {}).values())
    material = dict(segment=segment, prompt=prompt, missing=missing, sources=actual,
                    script=[s for s in script if s["id"] == segment], shots=windows,
                    references=references)
    basis = sha256_bytes(canonical(material))
    folder = out / "missing-continuity" / basis
    # Keep the original key so interrupted pre-upgrade jobs can find their
    # actual last draft. No changes to the frozen delivery or submitted jobs.
    completed = folder / "resolved.json"
    if completed.is_file():
        return _retained_prompt(json.loads(completed.read_bytes()), prompt, bindings, windows)
    feedback_path = folder / "feedback.json"
    feedback = json.loads(feedback_path.read_bytes()) if feedback_path.is_file() else {}
    attempt = feedback.get("attempt", 0) + 1
    source = _retained_prompt(feedback, prompt, bindings, windows)
    decision = feedback.get("decision")
    current_quotes = feedback.get("candidateQuotes", [])
    detached = list(feedback.get("detach", []))
    correction_path = folder / "decision-correction.json"
    correction = json.loads(correction_path.read_bytes()) if correction_path.is_file() else {}
    decision_attempt = correction.get("attempt", 0) + 1
    decision_dir = folder / "decisions" / str(decision_attempt)
    receipt = decision_dir / "continuity_resolution.json"
    if feedback and not decision and receipt.is_file():
        decision = json.loads(receipt.read_bytes())["result"]

    def finish(candidate, reason=""):
        h3rework.shot_window_mapping(candidate, windows)
        record = dict(prompt=candidate, decision=decision)
        if current_quotes:
            record["candidateQuotes"] = current_quotes
        if detached:
            record["detach"] = detached
        if reason:
            record.update(reason=reason, outstanding=feedback.get("reason", ""))
        record["checkedDraft"] = _draft_key(record)
        _retained_prompt(record, prompt, bindings, windows)
        write_atomic(completed, canonical(record))
        return candidate

    if attempt > 3:
        return finish(source, "承接补修已达上限，沿用最近有效稿")
    schema = dict(type="object", additionalProperties=False,
        properties=dict(action={"enum": ["沿用本段输入", "局部调整本段"]},
            reason={"type": "string", "minLength": 1},
            shots={"type": "array", "items": {"type": "integer", "enum": list(range(1, len(windows)+1))}},
            change={"type": "string"}), required=["action", "reason", "shots", "change"])
    material["prompt"] = source
    shared = (not source.startswith(videoformats.HAPPY_HEADER)
              and reworkwindows.shared(source, windows, range(1, len(windows)+1)))
    if shared:
        schema["properties"]["windowQuotes"] = reworkwindows.quote_schema(range(1, len(windows)+1))
        schema["required"].append("windowQuotes")
    moved = [dict(planned=b["plannedSlot"], actual=b["slot"], purpose=b["note"])
             for b in bindings if b.get("plannedSlot") != b["slot"] and "plannedSlot" in b]
    slot_note = ("缺帧记录中的图位是原计划号。实际图片已连续编号，以 references 为准。"
                 "不得把前移的图当作缺失帧。实际对应关系：" + json.dumps(moved, ensure_ascii=False)) if moved else ""
    try:
        decision = decision or media_verdict(data, delivery, "expert", "continuity_resolution", decision_dir,
            "你是本集专家。用中文写明判断和修改要求。先前判定的必要承接未取得合适帧，程序不能据此自动放弃承接。"
            "请对照前段真实审片结果、附带画面（如有）、后段实际绑定图及采用分镜，决定可执行的接法。"
            "若现有输入仍能保住核心事件和接点，选沿用本段输入，reason 说明为何无需该帧，shots 填 []、change 填空。"
            "否则仅局部调整后段对应镜头的起始状态、动作或衔接表现，选局部调整本段，shots 按 shots 数组从1编号，"
            "change 指明最小修改及达到什么效果即可采用。保留已采用剧情、关键动作、对白和先后次序；不重拍前段，不改其他段。"
            "不得编造来源中不存在的状态，也不得以缺帧为由要求导演点击或重新整集审核。"
            + slot_note + (reworkwindows.JOIN_GUIDANCE if shared else "") + "\n"
            + json.dumps(material, ensure_ascii=False)
            + ("\n仅补正上次回包问题：" + json.dumps(correction, ensure_ascii=False) if correction else ""),
            schema, images=images)["result"]
        if decision["action"] == "沿用本段输入":
            if decision["shots"] or decision["change"].strip() or decision.get("windowQuotes"):
                raise ValueError("沿用本段输入时不应同时派发改稿")
            return finish(source)
        if not decision["shots"] or not decision["change"].strip():
            raise ValueError("专家尚未指出本段需要调整的镜头和改法")
        if shared and not feedback and "windowQuotes" in decision:
            current_quotes = reworkwindows.evidence(source, windows, decision["shots"], decision)
    except ValueError as exc:
        if correction:
            raise
        write_atomic(correction_path, canonical(dict(attempt=decision_attempt, reason=str(exc))))
        raise MediaCallError("承接决定需要补正，将自动接续：" + str(exc)) from exc

    allowed = feedback.get("repairWindows") or list(dict.fromkeys(decision["shots"]))
    note = " ".join(f"[Shot {n}]" for n in allowed) + " " + feedback.get("reason", decision["change"])
    instructions = h3rework.writer_changes(source, windows, [note])
    assignment = dict(decision=decision, shots=windows, references=references, feedback=feedback)
    revised_quotes = []
    if source.startswith(videoformats.HAPPY_HEADER):
        assignment["allowedWindows"] = allowed
    elif current_quotes or (shared and reworkwindows.partially_named(source, windows, allowed)):
        assignment.update(allowedWindows=allowed, windowQuotes=[r for r in current_quotes if r["window"] in allowed])
    try:
        candidate = h3rework.compile_revision(data, delivery, source, instructions, bindings, folder,
            assignment=assignment, frame_paths=frame_paths,
            **({"revised_quotes": revised_quotes} if "windowQuotes" in assignment else {}))
    except h3rework.WriterRevisionError as exc:
        if feedback:
            return finish(source, str(exc))
        # The writer already used its one format correction. No valid draft yet.
        raise ValueError(str(exc)) from exc
    candidate = h3rework.sync_replaced_refs(candidate, bindings)
    h3rework.check_frame_locations(source, candidate, bindings)
    h3rework.shot_window_mapping(candidate, windows)
    seen = feedback.get("reviewed", [])
    digest = sha256_bytes(candidate.encode())
    if feedback and (candidate == source or digest in seen):
        return finish(source, "补修未产生新稿，保留最近有效稿和未解决意见")
    if revised_quotes:
        by_window = {r["window"]: r for r in current_quotes}
        by_window.update((r["window"], r) for r in revised_quotes)
        current_quotes = list(by_window.values())

    from . import expertrules
    item = expertrules.register_media(data, delivery, "package", f"{delivery}:{segment}:round-0:prompt",
        sha256_bytes(canonical([basis, digest])), f"12 {segment} 承接补修词稿", minimum=attempt)
    if item:
        expertrules.check_media_hold(data, delivery)
    if attempt == 3:
        return finish(candidate, "第三份有效承接补修词稿按上限采用")

    schema = decision_schema(["确认提交", "退回补修"])
    schema["properties"]["repairWindows"] = dict(type="array", items=dict(type="integer", enum=allowed))
    links = list(h3rework.displaced_links(candidate, bindings))
    check = ("用中文写明裁决理由。核对说话人、原话、画面文字和声音权限。核对承接缺帧后的局部补修是否落实专家改法，保留未点名镜头、剧情和对白。"
             "只决定确认提交或退回本轮补修，不扩大范围。退回时 repairWindows 仅列仍需修改的分镜窗口"
             "（shots 数组从1编号），确认时填 []。")
    if links:
        schema["properties"]["detach"] = dict(type="array", items=dict(type="string", enum=links))
        check += ("仅当换图造成主体错绑时，在 detach 中选出要解除的旧引用，其余填 []。"
                  "系统只移除对应主体定义的图片引用，保留镜头用图。仅需解除时选确认提交。")
    check += "\n" + json.dumps(dict(source=source, candidate=candidate, assignment=assignment,
                                    allowedWindows=allowed, links=links), ensure_ascii=False)
    verdict = media_verdict(data, delivery, "expert", "prompt_confirmation", folder / "checks" / str(attempt),
                            check, schema)["result"]
    if item:
        expertrules.record_media_decision(data, delivery, item, verdict, check)
    if verdict.get("detach"):
        candidate = h3rework.sync_replaced_refs(candidate, bindings, detach=verdict["detach"])
        detached.extend(verdict["detach"])
    if verdict["action"] == "退回补修":
        record = dict(attempt=attempt, reason=verdict["reason"], candidate=candidate, decision=decision,
                      repairWindows=verdict.get("repairWindows") or allowed, reviewed=[*seen, digest])
        if current_quotes:
            record["candidateQuotes"] = current_quotes
        if detached:
            record["detach"] = detached
        record["checkedDraft"] = _draft_key(record)
        _retained_prompt(record, prompt, bindings, windows)
        write_atomic(feedback_path, canonical(record))
        raise h3rework.WriterRevisionError("专家退回承接补修，写稿 AI 将自动接续：" + verdict["reason"])
    return finish(candidate)
