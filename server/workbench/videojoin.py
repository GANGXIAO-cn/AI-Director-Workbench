"""Let the episode expert resolve unavailable required continuity frames locally."""
import json

from .storage import canonical, file_sha256, sha256_bytes, write_atomic


def resolve_missing(data, delivery, segment, out, prompt, missing, sources, bindings=(), frame_paths=None):
    from . import h3rework, videoplan, videosegment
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
    completed = folder / "resolved.json"
    if completed.is_file():
        return json.loads(completed.read_bytes())["prompt"]
    schema = dict(type="object", additionalProperties=False,
        properties=dict(action={"enum": ["沿用本段输入", "局部调整本段"]},
            reason={"type": "string", "minLength": 1},
            shots={"type": "array", "items": {"type": "integer", "enum": list(range(1, len(windows)+1))}},
            change={"type": "string"}), required=["action", "reason", "shots", "change"])
    correction_path = folder / "decision-correction.json"
    correction = json.loads(correction_path.read_bytes()) if correction_path.is_file() else {}
    decision_attempt = correction.get("attempt", 0) + 1
    try:
        decision = media_verdict(data, delivery, "expert", "continuity_resolution", folder / "decisions" / str(decision_attempt),
            "你是本集专家。先前判定的必要承接未取得合适帧，程序不能据此自动放弃承接。"
            "请对照前段真实审片结果、附带画面（如有）、后段实际绑定图及采用分镜，决定可执行的接法。"
            "若现有输入仍能保住核心事件和接点，选沿用本段输入，reason 说明为何无需该帧，shots 填 []、change 填空。"
            "否则仅局部调整后段对应镜头的起始状态、动作或衔接表现，选局部调整本段，shots 按 shots 数组从1编号，"
            "change 指明最小修改及达到什么效果即可采用。保留已采用剧情、关键动作、对白和先后次序；不重拍前段，不改其他段。"
            "不得编造来源中不存在的状态，也不得以缺帧为由要求导演点击或重新整集审核。\n"
            + json.dumps(material, ensure_ascii=False)
            + ("\n仅补正上次回包问题：" + json.dumps(correction, ensure_ascii=False) if correction else ""),
            schema, images=images)["result"]
        if decision["action"] == "沿用本段输入":
            if decision["shots"] or decision["change"].strip():
                raise ValueError("沿用本段输入时不应同时派发改稿")
            candidate = prompt
        else:
            if not decision["shots"] or not decision["change"].strip():
                raise ValueError("专家尚未指出本段需要调整的镜头和改法")
            note = " ".join(f"[Shot {n}]" for n in dict.fromkeys(decision["shots"])) + " " + decision["change"]
            instructions = h3rework.writer_changes(prompt, windows, [note])
            feedback_path = folder / "feedback.json"
            feedback = json.loads(feedback_path.read_bytes()) if feedback_path.is_file() else {}
            attempt = feedback.get("attempt", 0) + 1
            assignment = dict(decision=decision, shots=windows, references=references, feedback=feedback)
            candidate = h3rework.compile_revision(data, delivery, prompt, instructions, bindings, folder,
                                                  assignment=assignment, frame_paths=frame_paths)
            verdict = media_verdict(data, delivery, "expert", "prompt_confirmation", folder / "checks" / str(attempt),
                "核对承接缺帧后的局部补修是否落实专家改法，保留未点名镜头、剧情和对白。"
                "只决定确认提交或退回本轮补修，不扩大范围。\n"
                + json.dumps(dict(source=prompt, candidate=candidate, assignment=assignment), ensure_ascii=False),
                decision_schema(["确认提交", "退回补修"]))["result"]
            if verdict["action"] == "退回补修":
                write_atomic(feedback_path, canonical(dict(attempt=attempt, reason=verdict["reason"], candidate=candidate)))
                raise h3rework.WriterRevisionError("专家退回承接补修，写稿 AI 将自动接续：" + verdict["reason"])
    except h3rework.WriterRevisionError:
        raise
    except ValueError as exc:
        write_atomic(correction_path, canonical(dict(attempt=decision_attempt, reason=str(exc))))
        raise MediaCallError("承接决定需要补正，将自动接续：" + str(exc)) from exc
    write_atomic(completed, canonical(dict(prompt=candidate, decision=decision)))
    return candidate
