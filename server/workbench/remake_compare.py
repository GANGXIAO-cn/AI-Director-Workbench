"""Visual evidence and optional writing advice for a specific remake version."""
from io import BytesIO
from time import time
import fcntl
import hashlib
import json
from pathlib import Path
import re
import threading

from jsonschema import validate

from .errors import Rejected
from .executors.base import ExecRequest
from .remake_frames import frame_sheets, SHEETS_PER_BATCH
from .storage import canonical, write_atomic


def read(path):
    return json.loads(path.read_bytes())


def record(path, value):
    write_atomic(path, canonical(value))
    return value


def run_dir(store, session, segment, version):
    return store._dir(session) / "generated_videos" / f"{segment}_R{version:02d}_run"


def sheet_files(source, start, duration, folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "frames.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        layout = frame_sheets(source, start, duration, folder)
    sheets = []
    for i in range(layout["sheetCount"]):
        times = layout["times"][i*layout["perSheet"]:(i+1)*layout["perSheet"]]
        sheets.append((folder/f"sheet-{i+1:06}.jpg", f"{times[0]:.3f}–{times[-1]:.3f} 秒，{len(times)} 帧，每行 {layout['columns']} 格"))
    return sheets


def original_sheets(store, state, seg):
    source = Path(state["video"]["path"])
    segment_key = f"{seg['id']}-{round(seg['start']*1000)}-{round(seg['end']*1000)}-{source.stat().st_mtime_ns}"
    folder = store._dir(state["id"])/"vision_run"/segment_key/"all-frames"
    return sheet_files(source, seg["start"], seg["duration"], folder)


def visual_batches(store, state, folder, source, target, instructions, still=False, assistant=False):
    reader = None
    batches = []
    if target:
        count = max(len(target), len(source))
        for index in range(count):
            a, at = source[index * len(source) // count]
            b, bt = target[index * len(target) // count]
            batches.append(([a, b], at, bt))
    else:
        for start in range(0, len(source), SHEETS_PER_BATCH):
            group = source[start:start + SHEETS_PER_BATCH]
            batches.append(([path for path, _ in group], "；".join(span for _, span in group), ""))
    schema = dict(type="object", additionalProperties=False,
                  properties={"evidence":{"type":"string"}, "needsChange":{"type":"boolean"}},
                  required=["evidence","needsChange"])
    results = []
    for index, (images, at, bt) in enumerate(batches):
        batch = folder / f"pair-{index+1}"
        batch.mkdir(parents=True, exist_ok=True)
        cached = batch/"answer.json"
        if cached.is_file():
            results.append(read(cached))
            continue
        if target:
            task = (f"图一是原片全帧拼图（{at}）。图二是" + ("导演指定的静态结果图。" if still else f"生成段全帧拼图（{bt}）。")
                    + "按事件对齐，指出原片和结果的时间、可见动作、构图或接触差异。区分主动改编与真实偏差。")
        else:
            task = (f"附件按时间排列，都是导演当前选中分段的原片全帧拼图（{at}）。"
                    "直接用中文回答导演的问题，标出所见动作或切镜的段内时间；把导演的改编要求和原片里实际可见的内容分开。")
        prompt = (task + "每格是一帧，按行依次阅读，只看有编号的格。描述画面事实时只依据本批实际可见画面，看不清就说明。"
                  "时间只适用于视频，不要推测声音。用中文返回 JSON，没有需要修正的偏差时 needsChange 为 false。\n" + instructions)
        work = batch/"work"
        work.mkdir(exist_ok=True)
        if reader is None:
            reader = store._resolve_vision_executor(state)
        executor,model = reader
        outcome = store._model_call(state, "vision", executor, ExecRequest(batch.name,"create","draft",prompt,schema,
                                  "ephemeral",work,model=model,images=images,timeout=180,
                                  follow_background_receipt=not assistant))
        if not outcome.ok:
            raise Rejected(outcome.diagnostic or "视觉对比失败")
        validate(outcome.structured, schema)
        if not outcome.structured["evidence"].strip():
            raise Rejected("视觉模型未给出可核查的观察")
        result = dict(outcome.structured,sourceRange=at,targetRange=bt)
        results.append(record(cached,result))
    return results


def version_report(folder, version):
    path = folder / "comparison.json"
    if path.is_file():
        report = read(path)
        if report["status"] != "waiting":  # old automatically queued version
            return report
    if (folder / "input.json").is_file():
        return dict(version=version, status="idle")
    return None


def compare_version(store, session, segment, version):
    from .remake import probe_video
    folder = run_dir(store,session,segment,version)
    report = folder/"comparison.json"
    with (folder/"comparison.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        result = version_report(folder, version)
        if not result or not result.get("manual") or result["status"] not in ("queued", "running"):
            return
        result.update(status="running",version=version)
        result.pop("error",None)
        record(report,result)
        try:
            state = store.load(session)
            data = read(folder/"input.json")
            seg = data["segment"]
            if not result.get("evidence"):
                target = folder.parent/f"{segment}_R{version:02d}.mp4"
                duration = probe_video(target)["duration"]
                source = original_sheets(store,state,seg)
                generated = sheet_files(target,0,duration,folder/"generated-frames")
                bindings = [dict(name=b.get("name"),subject=b.get("subjectLabel")) for b in data["prompt"].get("bindings",[])]
                context = data["instructions"]+"\n本版实投提示词："+data["prompt"]["promptText"]+"\n角色绑定："+json.dumps(bindings,ensure_ascii=False)
                batches = visual_batches(store,state,folder,source,generated,context)
                evidence = "\n\n".join((f"原片 {b['sourceRange']} · 生成段 {b['targetRange']}\n" if b.get("sourceRange") else "")+b["evidence"] for b in batches)
                result.update(evidence=evidence, needsChange=any(b["needsChange"] for b in batches),
                              originalPrompt=data["prompt"]["promptText"])
                record(report,result)
            evidence = result["evidence"]
            if result["needsChange"]:
                snapshot = dict(state, prompts={segment:data["prompt"]})
                edit = store._apply_prompt_edit_with_model(snapshot,segment,
                    "根据以下实际对照，仅修正明确偏差，保留其他镜头、绑定和无 BGM 要求。\n"+evidence, explain=True)
                if not edit or not edit["validation"]["ok"]:
                    raise Rejected("建议稿未通过分段提示词校验，已保留视觉对比")
                result.update(suggestion=edit["promptText"],changeNote=edit.get("changeNote",""))
            result["status"] = "ready"
        except Exception as exc:
            result.update(status="error",error=str(exc)[:600])
        result["finishedAt"] = time()
        record(report,result)


def schedule(store, session, segment, version):
    threading.Thread(target=compare_version,args=(store,session,segment,version),daemon=True).start()


def recover(store):
    for path in store.root.glob("*/generated_videos/*_run/input.json"):
        match = re.fullmatch(r"(S\d+)_R(\d+)_run",path.parent.name)
        if not match:
            continue
        segment, version = match.groups()
        if not (path.parent.parent/f"{segment}_R{version}.mp4").is_file():
            continue
        report = path.parent/"comparison.json"
        if report.exists():
            current = read(report)
            if current.get("manual") and current["status"] in ("queued", "running"):
                schedule(store,path.parents[2].name,segment,int(version))
            elif current["status"] == "running" and not current.get("manual"):
                # Only mark an interrupted legacy run if no live worker owns it.
                with (path.parent/"comparison.lock").open("a") as lock:
                    try:
                        fcntl.flock(lock.fileno(),fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    current = read(report)
                    if current["status"] == "running" and not current.get("manual"):
                        record(report,dict(current,status="error",error="上次对比已中断，可手动继续。"))


def segment_adaptation(state, segment):
    prompt = state.get("prompts", {}).get(segment) or {}
    assets = []
    for asset in state.get("assets", []):
        if segment not in asset.get("segments", []):
            continue
        assets.append({"原名": asset.get("origName"), "目标": asset.get("boundAssetName"),
                       "处理": asset.get("actionMode"), "补入角色": bool(asset.get("isAddedRole")),
                       "本段动作要求": asset.get("addedActionBySegment", {}).get(segment, "")})
    bindings = [{"主体": b.get("subjectLabel"), "图号": b.get("pictureLabel"), "名称": b.get("name")}
                for b in prompt.get("bindings", [])]
    return {"本集初步要求": state.get("initialInstructions", ""), "本段素材设置": assets,
            "本段提示词绑定": bindings, "当前提示词": prompt.get("promptText", "")}


def assistant_image(store, state, image_id):
    session = state["id"]
    image = None
    if image_id and re.fullmatch(r"upload-[0-9a-f]{64}",image_id):
        image = store._dir(session)/"assistant_media"/(image_id+".png")
        if not image.is_file():
            raise Rejected("未找到本次上传的图片")
    elif image_id:
        asset = next((a for a in state["assets"] if a["id"]==image_id),None)
        if not asset:
            raise Rejected("请选择本集结果图")
        raw, _, _ = store._resolve_asset_image_bytes(asset)
        image_id = save_image(store, session, BytesIO(raw))
        image = store._dir(session)/"assistant_media"/(image_id+".png")
    return image_id, image


def inspect_assistant_segment(store, state, seg, image, question, turn_id):
    segment = seg["id"]
    bounds = [seg["start"], seg["end"]]
    adaptation = segment_adaptation(state, segment)
    stamp = hashlib.sha256(canonical([turn_id, segment, str(image), bounds, question, adaptation,
                                     state["models"].get("visionModel"),state["models"].get("visionEffort")])).hexdigest()
    folder = store._dir(state["id"])/"assistant_runs"/stamp
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/"compare.lock").open("a") as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
        evidence = visual_batches(store,state,folder,original_sheets(store,state,seg),[(image,"")] if image else [],
                                  "核对改编是否按要求写入时，对照本段素材设置、主体图号和当前提示词，"
                                  "先用角色名称直接说明具体位置、动作及是否符合要求；有遗漏或矛盾就指出。"
                                  "补入角色来自改编。角色绑定或导演要求本身不能证明动作已写入；没有提示词时只说明已有安排。"
                                  "区分原片可见事实、提示词安排与生成结果；不得凭文字声称生成画面或声音已经实现。"
                                  "\n本段改编资料：" + json.dumps(adaptation, ensure_ascii=False)
                                  + "\n导演的问题：" + question, still=True,
                                  assistant=True)
    reply = "\n\n".join((f"原片 {item['sourceRange']}\n" if len(evidence) > 1 and item.get("sourceRange") else "")+item["evidence"] for item in evidence)
    return reply


def save_image(store, session, stream):
    from PIL import Image, UnidentifiedImageError
    store.load(session)
    try:
        with Image.open(stream) as im:
            output = BytesIO()
            im.convert("RGB").save(output, format="PNG")
    except (OSError, UnidentifiedImageError, ValueError) as exc:
        raise Rejected("请选择可读取的图片") from exc
    raw = output.getvalue()
    key = "upload-" + hashlib.sha256(raw).hexdigest()
    path = store._dir(session)/"assistant_media"/(key+".png")
    path.parent.mkdir(exist_ok=True)
    if not path.exists():
        write_atomic(path, raw)
    return key


def generated_asset(store, session, raw):
    key = save_image(store,session,BytesIO(raw))
    return store._dir(session)/"assistant_media"/(key+".png"), f"/api/remake/sessions/{session}/assistant/image/{key}"


def remember_image(asset,url):
    versions = asset.setdefault("imageVersions",[])
    key = url.rsplit("/",1)[-1]
    if key.startswith("upload-") and key not in versions:
        versions.append(key)


def decide(store, session, segment, version, action, prompt):
    state = store.load(session)
    item = next((v for v in state.get("videos", {}).get(segment, {}).get("versions", [])
                 if v["version"] == version and v.get("comparison")), None)
    if not item:
        raise Rejected("这一版没有对比记录")
    if action == "apply":
        return store.generate_segment_video(session,segment,comparison_version=version,suggested_prompt=prompt)
    folder = run_dir(store,session,segment,version)
    with (folder/"comparison.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return store.load(session)
        path = folder/"comparison.json"
        report = version_report(folder, version)
        if action in ("start","retry") and report["status"] in ("queued","running"):
            return store.load(session)
        if action == "keep" and report["status"] in ("ready","kept"):
            record(path,dict(report,status="kept"))
        elif (action, report["status"]) in (("start","idle"), ("retry","error")):
            report.pop("finishedAt", None)
            report.pop("error", None)
            record(path,dict(report,status="queued",manual=True,startedAt=time()))
        else:
            raise Rejected("当前版本无法执行这项操作")
    if action in ("start","retry"):
        schedule(store,session,segment,version)
    return store.load(session)
