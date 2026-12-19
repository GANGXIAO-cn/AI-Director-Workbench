"""PUGGY ROOM's packaged editing skill and its episode-specific editing plan."""
import json
from dataclasses import dataclass, replace
from math import fsum
import os
import subprocess
import sys
from pathlib import Path

from jsonschema import ValidationError, validate

from .executors.base import supports_images, ExecRequest
from .storage import canonical, sha256_bytes, write_atomic
from .production_steps import step
from .filmconversation import keep_previous_reply
from .finecutrevision import belongs, merge_shots, saved_local_decision, selected_cuts
from .videosegment import episode_expert

MIN_FINAL_SECONDS = 60
SKILL = Path(__file__).resolve().parents[2] / "resources/skills/milo-leo-finecut"


def episode_editing_policy(data: Path, delivery: str) -> dict:
    """Read the owning project's explicit rendering policy; legacy projects keep their default."""
    import sqlite3
    from .methodpack import CONFIGS, load_config
    path = Path(data) / "workbench.sqlite"
    if not path.is_file():
        return dict(includeBrandOutro=True, instructions="")
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        record = db.execute("SELECT p.config_id,p.production FROM delivery d JOIN episode e ON e.id=d.episode_id "
                            "JOIN project p ON p.id=e.project_id WHERE d.id=?", (delivery,)).fetchone()
    if not record:
        return dict(includeBrandOutro=True, instructions="")
    prod = {**load_config(record[0]).get("production", {}), **json.loads(record[1])}
    method = prod.get("finecutMethod")
    return dict(includeBrandOutro=prod.get("brandStingEnabled", True),
                instructions=(CONFIGS / method).read_text() if method else "")


def episode_min_final_seconds(data: Path, delivery: str) -> int:
    """Return 0 when the episode's kickoff spec sets targetDuration='story_driven', else 60."""
    db_path = Path(data) / "workbench.sqlite"
    if db_path.is_file():
        import sqlite3
        try:
            with sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True) as db:
                row = db.execute(
                    "SELECT k.spec FROM delivery d JOIN kickoff k ON k.episode_id=d.episode_id WHERE d.id=?",
                    (delivery,),
                ).fetchone()
            if row and row[0]:
                spec = json.loads(row[0])
                if isinstance(spec, dict) and spec.get("targetDuration") == "story_driven":
                    return 0
        except (sqlite3.Error, ValueError, TypeError):
            pass
    return MIN_FINAL_SECONDS


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


STRING, NUMBER = {"type":"string"}, {"type":"number"}
CUT = obj(segment=STRING, start=NUMBER, end=NUMBER, speed=NUMBER, note=STRING)
EVENT = obj(segment=STRING, second=NUMBER, name=STRING)
PLAN = obj(summary=STRING, cuts=dict(type="array", items=CUT), events=dict(type="array", items=EVENT),
           musicBreaks=dict(type="array", items=obj(segment=STRING, start=NUMBER, end=NUMBER)))


REFRAME = obj(segment=STRING, start=NUMBER, end=NUMBER, zoom=NUMBER, x=NUMBER, y=NUMBER)
CUTAWAY = obj(segment=STRING, start=NUMBER, end=NUMBER, sourceSegment=STRING, sourceStart=NUMBER)
WINDOW = obj(start=NUMBER, end=NUMBER)
LOCAL_PLAN = obj(**PLAN["properties"], cutaways=dict(type="array", items=CUTAWAY), reframes=dict(type="array", items=REFRAME))
REPLAN = obj(**LOCAL_PLAN["properties"], visualChecks=dict(type="array", items=obj(before=WINDOW, after=WINDOW)))


@dataclass
class RetainedPicture:
    explanation: dict


def executable(plan):
    return dict(cuts=[[c["segment"], round(c["start"]*30), round(c["end"]*30), c["speed"]]
                      for c in plan["cuts"]], cutaways=plan.get("cutaways", []), reframes=plan.get("reframes", []), musicBreaks=plan["musicBreaks"])


def check_picture_edits(plan, source_frames):
    last_stop = {}
    for edit in plan.get("cutaways", []):
        sid, source = edit["segment"], edit["sourceSegment"]
        first, stop, source_first = [round(edit[k]*30) for k in ("start", "end", "sourceStart")]
        if not (0 <= first < stop and first >= last_stop.get(sid, 0) and any(
                c["segment"] == sid and round(c["start"]*30) <= first < stop <= round(c["end"]*30)
                for c in plan["cuts"])):
            raise ValueError("换画面的区间须按时间排列且位于本段保留剪点内")
        if source not in (source_frames or {}) or source_first < 0 or source_first+stop-first > source_frames[source]:
            raise ValueError("替换镜头超出本次采用的源素材范围")
        if sid == source and first == source_first:
            raise ValueError("替换镜头与原镜头使用了相同的帧")
        last_stop[sid] = stop
    last = {}
    for frame in plan["reframes"]:
        sid, a, b = frame["segment"], frame["start"], frame["end"]
        if not (round(b*30) > round(a*30) and a >= last.get(sid, 0) and 1 < frame["zoom"] <= 4
                and 0 <= frame["x"] <= 1 and 0 <= frame["y"] <= 1 and any(
                    c["segment"] == sid and c["start"] <= a < b <= c["end"] for c in plan["cuts"])):
            raise ValueError("局部构图须位于一个保留镜头内，按时间排列且互不重叠")
        last[sid] = b


def check_revision(plan, baseline, previous_timeline=None, source_frames=None):
    check_picture_edits(plan, source_frames)
    if baseline is not None and executable(plan) == executable(baseline):
        raise ValueError("这次只改了说明，没有可执行的剪点、画面或配乐调整。请落实导演反馈；素材做不到时说明具体原因。")
    if not plan["visualChecks"]:
        raise ValueError("重排画面必须提供与导演原话对应的旧成片和新版验收区间")
    for check in plan["visualChecks"]:
        for w in check.values():
            if not 0 <= w["start"] < w["end"]:
                raise ValueError("验收区间必须为成片中的有效起止时间")

    if baseline and previous_timeline and len(previous_timeline) == len(baseline["cuts"]):
        allowed = {cut["segment"] for cut,t in zip(baseline["cuts"], previous_timeline)
                   for check in plan["visualChecks"]
                   if t["out0"] < check["before"]["end"] and t["out1"] > check["before"]["start"]}
        old, new = executable(baseline), executable(plan)
        def by_segment(value, sid):
            return ([c for c in value["cuts"] if c[0] == sid],
                    [r for r in value["reframes"] if r["segment"] == sid],
                    [r for r in value["cutaways"] if r["segment"] == sid],
                    [m for m in value["musicBreaks"] if m["segment"] == sid])
        for sid in {c[0] for c in [*old["cuts"], *new["cuts"]]} - allowed:
            if by_segment(old, sid) != by_segment(new, sid):
                raise ValueError(sid + " 不在本次反馈对应的旧成片区间，请保留该段原剪法")


class MusicMixError(Exception):
    """Local music encoding failed after the edit plan was saved."""


def is_music_mix_failure(error):
    # Older receipts contain only the first 500 characters of the subprocess exception.
    return ("subprocess.CalledProcessError" in error and "ffmpeg" in error
            and "-filter_complex" in error and "[0:a]atrim=" in error and "afade=" in error)


def run_skill(action, work):
    from .finecutmedia import active_work, operation_fd
    env = {**os.environ, "PYTHONUNBUFFERED":"1"}
    root = active_work.get()
    if root:
        env.update(ADW_GENERATED_FINECUT=str(root), PYTHONPATH=os.pathsep.join(
            (str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH", ""))))
    fd = operation_fd.get()
    if fd is not None:
        env["ADW_FINECUT_LOCK_FD"] = str(fd)
    result = subprocess.run([sys.executable, str(SKILL/"launch.py"), "finecut/workbench_run.py", action, str(work)],
                            env=env, pass_fds=(fd,) if fd is not None else (), capture_output=True, text=True, timeout=3600)
    if result.returncode:
        error = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "精剪工具未能完成"
        if action == "finish" and is_music_mix_failure(error):
            diagnostic = result.stderr.partition("Traceback (most recent call last):")[0].strip().splitlines()
            raise MusicMixError("精剪配乐混音失败：" + (diagnostic[-1] if diagnostic else error))
        raise ValueError(error)


def check_plan(plan, clips):
    try:
        validate(plan, PLAN)
    except ValidationError as error:
        raise ValueError("精剪专家返回的剪辑表格式不完整") from error
    order = list(clips)
    last_index, last_end = -1, 0
    for cut in plan["cuts"]:
        sid = cut["segment"]
        if sid not in clips:
            raise ValueError("剪辑表包含其他集的分段")
        i = order.index(sid)
        review = clips[sid]["review"]
        if (i < last_index or i == last_index and cut["start"] < last_end or
                not review["usableStart"] <= cut["start"] < cut["end"] <= review["usableEnd"] or
                cut["end"] - cut["start"] < .08 or not .5 <= cut["speed"] <= 2):
            raise ValueError(f"{sid} 的剪辑表超出采用区间或镜头次序冲突")
        last_index, last_end = i, cut["end"]
    if not plan["cuts"]:
        raise ValueError("剪辑表中没有可用画面")
    for field, label in (("events", "声音事件"), ("musicBreaks", "停乐区间")):
        for index, item in enumerate(plan[field], 1):
            cuts = [c for c in plan["cuts"] if c["segment"] == item["segment"]]
            # A sound anchor needs a retained frame; an interval may end at the cut's end.
            if field == "events":
                valid = any(c["start"] <= item["second"] < c["end"] for c in cuts)
                timing = f'{item["second"]} 秒'
            else:
                valid = any(c["start"] <= item["start"] < item["end"] <= c["end"] for c in cuts)
                timing = f'{item["start"]}–{item["end"]} 秒'
            if not valid:
                retained = "、".join(f'{c["start"]}–{c["end"]} 秒' for c in cuts) or "无"
                raise ValueError(f'{item["segment"]} 第 {index} 项{label}（{timing}）超出保留画面；'
                                 f'本段保留区间：{retained}。声音节点须落在保留画面内；'
                                 '停乐区间须分别落在单个保留镜头内，可随镜头结束，不得跨过删掉的画面。')


def check_hold_revision(cuts, scope):
    """A local hold repair may only remove source frames inside the named window."""
    sid = scope["segment"]
    start, end = scope["window"]
    baseline = scope["previousCuts"]
    def points(rows):
        return [(c["segment"], round(c["start"]*30), round(c["end"]*30), c["speed"]) for c in rows]
    if points(c for c in cuts if c["segment"] != sid) != points(c for c in baseline if c["segment"] != sid):
        raise ValueError("未点名的分段必须逐刀沿用原起止和速度")
    original, = [c for c in baseline if c["segment"] == sid]
    local = [c for c in cuts if c["segment"] == sid]
    if (original["speed"] != 1 or not original["start"] <= start < end <= original["end"]
            or not local or points(local)[0][1] != round(original["start"]*30)
            or points(local)[-1][2] != round(original["end"]*30)):
        raise ValueError("须保留停顿前后的全部原片和原出点")
    for left, right in zip(local, local[1:]):
        if round(left["end"]*30) != round(right["start"]*30) and not (
                round(start*30) <= round(left["end"]*30) < round(right["start"]*30) <= round(end*30)):
            raise ValueError("只能在指定停顿范围内收紧剪点")
    for c in local:
        if c["speed"] != 1 and not (start <= c["start"] < c["end"] <= end):
            raise ValueError("停顿以外必须保留原速")
    retained = sum(max(0, min(c["end"], end) - max(c["start"], start)) / c["speed"] for c in local)
    if abs(retained - scope["retainSeconds"]) > 1/30:
        raise ValueError(f"指定停顿须保留约 {scope['retainSeconds']} 秒，当前为 {retained:.3f} 秒")


def director_enabled_score(work, inputs):
    receipt = work/"音轨修复/result.json"
    if not receipt.is_file():
        return False
    result = json.loads(receipt.read_bytes())
    return bool(result.get("directorRequest") and result.get("musicSeconds")
                and result.get("bgmSha256") == inputs["bgmSha256"])


def editing_plan(data, delivery, work, inputs, changes=(), baseline=None, previous_timeline=None, retry_finding=None,
                 hold_revision=None, pending_changes=None):
    from .filmedit import script_material
    executor, slot, conn, root = episode_expert(data, delivery, "create", "finecut")
    script = (root/"03_精剪交接.md")
    brief = script.read_text() if script.is_file() else ""
    screenplay, dialogue = script_material(root)
    segments = json.loads((work/"segments.json").read_bytes())["segments"]
    script_order = [s["id"] for s in screenplay.get("shootingSegments", [])]
    required = set(script_order)
    source_ids = [c["segment"] for c in inputs["clips"]]
    if required.difference(source_ids):
        raise ValueError("采用剧本的分段缺少原片：" + "、".join(sorted(required.difference(source_ids))))
    if [sid for sid in source_ids if sid in required] != script_order:
        raise ValueError("采用原片的段序与剧本不符")
    dialogue.update(op["segment"] for change in changes for op in change["edits"] if op["action"] == "restore_dialogue")
    protected = {sid:round(s["rough_t1"]-s["rough_t0"], 4) for sid,s in zip(source_ids, segments) if sid in dialogue}
    if dialogue.difference(protected):
        raise ValueError("无法定位对白原片：" + "、".join(sorted(dialogue.difference(protected))))
    requests = changes if pending_changes is None else pending_changes
    corrections = [change["text"] for change in requests if any(op["action"] == "replan" for op in change["edits"])]
    target_ids={op['segment'] for change in requests for op in change['edits'] if op['action']=='replan' and op.get('segment')}
    from . import cutwindows
    windows = []
    for change in requests:
        for op in change['edits']:
            if op.get('action') == 'replan' and 'sourceWindows' in op:
                cutwindows.validate_windows(op)
                windows.extend(op['sourceWindows'])
    from .filmedit import replan_targets
    for change in requests:
        if (baseline or (work/'expert-plan.json').is_file()) and any(op['action']=='replan' and not op['segment'] for op in change['edits']):
            target_ids.update(replan_targets(data,delivery,work,change['text'],{c['segment']:c.get('review',{}) for c in inputs['clips']}))
    if hold_revision and hold_revision.get('segment'):
        target_ids.add(hold_revision['segment'])
    reports = json.loads((work/"体检/analysis.json").read_bytes())
    beats = json.loads((work/"bgm_beats.json").read_bytes())
    rules = (SKILL/"SKILL.md").read_text() + (SKILL/"references/intake-handoff.md").read_text()
    min_seconds = episode_min_final_seconds(data, delivery)
    outro_seconds = json.loads((work/"outro-duration.json").read_bytes())
    context = dict(minFinalSeconds=min_seconds, outroSeconds=outro_seconds, handoff=brief, clips=inputs["clips"], segments=segments,
                   adoptedScript=screenplay, dialogueDurations=protected, directorCorrections=corrections,
                   issues=reports["issues"], shots=reports["shots"], music={k:beats[k] for k in ("bpm","downbeats","duration")})
    if inputs.get("musicState") == "backup":
        context["music"] = {"state": "备用"}
        rules += "\n本集独立配乐只作备用，不混入，不按备用曲卡拍，保留原声及对白，musicBreaks 填空数组。"
    elif inputs.get("bgmListened") and inputs.get("bgmListening"):
        context["music"]["试听意见"] = inputs["bgmListening"]
        rules += "\n配乐试听意见的秒数从原曲开头算。结合真实剪点参考情绪与转折，不强行卡拍，不改剧情和对白。"
    if hold_revision:
        context["已审核候选片的局部返修"] = hold_revision
        rules += ("\n接续上次专家裁决。previousCuts 为候选片实际剪点，只修改点名段在 window 内的停顿，"
                  "以原片秒数填写 cuts，可跳过静止画面中间一段，使停顿合计为 retainSeconds。"
                  "其余画面、段序、剪点、原速和配乐安排沿用，musicBreaks 填空数组。")
    if director_enabled_score(work, inputs):
        context["directorAudioCorrection"] = (
            "导演已确认使用本集已生成的独立配乐；原片无原生配乐不等于关闭后期配乐。"
            "此前交接中因原生配乐状态产生的全片停乐安排已纠正，不再沿用。"
        )
    policy = episode_editing_policy(data, delivery)
    if policy["instructions"]:
        context["projectEditingPolicy"] = policy
        rules += "\n\n以下是导演明确指定的本项目精剪要求，片尾和时长按此执行：\n" + policy["instructions"]
    timing = root / "分段与时长预算.json"
    if timing.is_file():
        context["scriptSeconds"] = json.loads(timing.read_bytes()).get("total_ms",0)/1000
    path = work/"expert-plan.json"
    clips = {c["segment"]:c for c in inputs["clips"]}
    has_prior_plan = path.exists()
    if has_prior_plan and baseline is None:
        baseline = json.loads(path.read_bytes())["plan"]
    if retry_finding:
        target_ids = set(retry_finding['targetSegments'])
    is_revision = bool(corrections and baseline is not None)
    local_edit = bool(retry_finding and retry_finding.get("targetCuts") and not is_revision and not hold_revision)
    schema = REPLAN if is_revision else PLAN
    if baseline and target_ids:
        if windows:
            context['仅可修改以下原拍摄段的片内毫秒区间'] = windows
            rules += ("\n点名原拍摄段时，仅改指定片内范围。保留同段其余剪点、取景、换镜、原声事件和停乐安排。"
                      "跨窗口的效果也沿用原样。点名范围内需要保留的效果须列出。")
        context['本轮允许修改的段']=sorted(target_ids)
        context['clips']=[c for c in inputs['clips'] if c['segment'] in target_ids]
        context['segments']=[v for sid,v in zip(source_ids,segments) if sid in target_ids]
        context['adoptedScript']={'shootingSegments':[r for r in screenplay.get('shootingSegments',[]) if r.get('id') in target_ids]}
        context['sourceSegments']=source_ids
        context['dialogueDurations']={sid:ms for sid,ms in protected.items() if sid in target_ids}
    images=[Path(p) for p in reports["contact_sheets"]]
    if retry_finding:
        context["未通过的成片验收"] = retry_finding['验收意见']
    if baseline and target_ids:
        affected=[v for sid,v in zip(source_ids,segments) if sid in target_ids]
        bounds=[(v['rough_t0'],v['rough_t1']) for v in affected]
        def overlaps(row):
            return any(row.get('t0',0)<end and row.get('t1',0)>start for start,end in bounds)
        context['issues']=[r for r in reports['issues'] if overlaps(r)]
        context['shots']=[r for r in reports['shots'] if overlaps(r)]
        pages={i//8 for i,r in enumerate(reports['shots']) if overlaps(r)}
        images=[path for i,path in enumerate(images) if i in pages]
        context.pop('handoff',None)
        for name,field in [('previousBaseCuts','cuts'),('previousCutaways','cutaways'),('previousReframes','reframes')]:
            context[name]=[r for r in baseline.get(field,[]) if r['segment'] in target_ids]
        if windows:
            for name, field in (("previousMusicBreaks", "musicBreaks"), ("previousEvents", "events")):
                context[name] = [r for r in baseline.get(field, []) if r["segment"] in target_ids]
        context['previousPublishedTimeline']=[dict(v,segment=cut['segment']) for cut,v in zip(baseline['cuts'],previous_timeline or []) if cut['segment'] in target_ids]
    if local_edit:
        schema = LOCAL_PLAN
        indices = retry_finding["targetCuts"]
        opened = [baseline["cuts"][i] for i in indices]
        context["previousBaseCuts"] = opened
        context["previousPublishedTimeline"] = [
            dict(previous_timeline[i], segment=baseline["cuts"][i]["segment"]) for i in indices]
        for key, field in (("previousCutaways", "cutaways"), ("previousReframes", "reframes"),
                           ("previousEvents", "events"), ("previousMusicBreaks", "musicBreaks")):
            context[key] = [r for r in baseline.get(field, []) if belongs(r, opened)]
        context["专家指定改法"] = retry_finding.get("revisions", [])
        context["所审成片"] = retry_finding.get("reviewedVideo")
        rules += ("\n本轮只提交 previousBaseCuts 列出的镜头及镜内声音锚点、停乐安排，保留需要沿用的项。"
                  "previousPublishedTimeline 与这些镜头逐个对应，out0/out1 为成片秒数。按专家指定改法处理实际接点，"
                  "保留的镜头也要列出，删除的镜头才省略。其他镜头由工作台锁定。"
                  "可在保留镜头的段内原片秒数 start/end 内用 reframes 调整构图（zoom 大于1至4，x/y 为0至1），"
                  "或用 cutaways 换成已采用素材 sourceSegment 从 sourceStart 秒起的等长画面。无操作填空数组。"
                  "只改说明不能改变画面。因剧本或素材限制须保留画面时，沿用原剪点和效果，在 summary 说明理由。")
    basis = [schema, context, rules, slot, inputs["bgmSha256"]]
    if windows and baseline:
        basis.append([baseline, previous_timeline])
    stamp = sha256_bytes(canonical(basis))
    explanation = work / "保留画面说明.json"
    if local_edit and explanation.is_file():
        saved = json.loads(explanation.read_bytes())
        if saved["stamp"] == stamp:
            return RetainedPicture(saved["explanation"])
    if has_prior_plan:
        saved = json.loads(path.read_bytes())
        if saved["stamp"] == stamp:
            if windows and baseline:
                cutwindows.check_plan(baseline, saved["plan"], windows, target_ids)
            return saved["plan"]
    revision_guidance = (
        "导演反馈按原话逐项落实，不得擅自换成别的目标。最新纠错针对上一版成片时间。"
        "可用 cutaways 单独换画面：segment、start/end 指目标原片段内区间；sourceSegment、sourceStart 指本集已采用原片中等长镜头的来源段号和起点秒数。可从同段或其他已采用段选镜。原对白及声音沿用目标区间。只选实际看得到且符合采用剧本和导演原话的画面，保留未涉及的已用换镜。无需换镜填空数组。"
        "局部重新构图必须写入 reframes：段内原片 start/end 秒、放大 zoom、水平和垂直裁切位置 x/y（0 左/上，1 右/下）。"
        "只改画面，不剪断对白。note 和 summary 只是说明，无法执行操作。保留仍需沿用的旧构图。"
        "visualChecks 列出反馈涉及的每处修改在旧成片 before 和候选成片 after 中的起止秒数，包含衔接前后。"
        "如果原话要求看见某个状态，不得用把它藏到画外来代替。素材无法达到要求时，在 summary 说明缺少什么，不伪造改动。"
        if is_revision else ""
    )
    task = work/"expert"
    task.mkdir(exist_ok=True)
    duration_rule = (
        "成片含实际品牌片尾达到 minFinalSeconds 即通过时长要求，无上限。交接和分段里的时长只用于前期规划。按剧情和节奏选镜，不为贴近规划时长拉长、缩短或报告差额。note 说明这一刀。"
        if min_seconds > 0
        else "本集全片时长由故事决定（minFinalSeconds=0，无 60 秒下限）。按实际剧情因果、表演和节奏自然选镜收紧停顿，不为凑时长保留冗余等待或拖慢镜头。note 说明这一刀。"
    )
    req = ExecRequest("finecut-"+stamp[:16], "finecut", "draft",
                      "你是本集精剪师。按随附完整技能、采用版的逐段审片、实际镜头联系表和交接定剪。"
                      "全部分段都有真实视频。依据实际表演、剧情和接点优先选优秀镜头，采用剧本是最高剪辑依据。逐段保留剧情因果、关键动作、人物反应、全部对白及先后次序。不得自行删戏、改意或新增剧情。只可在不影响这些内容的前提下收紧停顿。视觉审片建议不能覆盖剧本。按 directorCorrections 基于 previousBaseCuts 修改，保留无关剪点。已记录的数值微调由渲染器单独应用。dialogueDurations 中的分段没有实测逐句时间，整段保留原速原声，从0到所列时长；不得依据嘴型猜剪点。cuts 按原段顺序，每段可含多个保留镜头，起止用各段原片秒数，其余分段落在 usableStart/End 内。"
                      + duration_rule +
                      "events 只写确有依据的画内声锚点，musicBreaks 可指定为动作让位的停乐区间，均用各段原片秒数。"
                      "声音节点必须位于保留镜头内（不含结束点）；停乐区间起点须小于终点，可恰好覆盖一个保留镜头，不能跨过已删画面，跨镜头时分项填写。"
                      "按每刀 (end-start)/speed 核算正片时长，再加 outroSeconds 得到成片时长。speed 默认 1，只在动作或喜剧反应需要时适度变速。不要虚报时长。体检测得的疑点须结合图像判断。注明未验证的录音细节。\n" + rules + "\n" +
                      revision_guidance + "\n" + json.dumps(context, ensure_ascii=False), schema, "ephemeral", task, slot.get("model"),
                      slot.get("effort"), images=images, connection=conn)
    from .mediarequests import request_lock, run_call
    with request_lock(task, "finecut"):
        for attempt in range(2):
            executor, slot, conn, _ = episode_expert(data, delivery, "create", "finecut")
            req.model, req.effort, req.connection = slot.get("model"), slot.get("effort"), conn
            step("写稿 AI 正在拟剪辑表")
            result, _ = run_call(
                executor, req, base_attempt=attempt + 1,
                error_prefix="写稿人未完成剪辑表：",
                unknown_message="精剪拟表请求结果未知，已停止自动重试；手动恢复可重新提交未完成拟表，保留现有素材",
            )
            plan = result.structured
            if isinstance(plan, dict):
                from .structure import bind_unique
                if local_edit:
                    # The previous plan format had no fields for picture effects.
                    plan.setdefault("cutaways", context["previousCutaways"])
                    plan.setdefault("reframes", context["previousReframes"])
                for field in ('cuts','cutaways','reframes','events','musicBreaks'):
                    bind_unique(plan.get(field), 'segment', target_ids if baseline and target_ids else source_ids)
            try:
                validate(plan, schema)
                if local_edit:
                    # Protected dialogue stays one continuous shot, including when the
                    # editor proposed splitting it or omitted it in a visual correction.
                    plan["cuts"] = ([c for c in plan["cuts"] if c["segment"] not in protected]
                                    + [c for c in opened if c["segment"] in protected])
                    merge_shots(plan, retry_finding, source_ids)
                elif baseline and target_ids:
                    for field in ('cuts','cutaways','reframes','musicBreaks','events'):
                        if field not in plan:continue
                        patches=[r for r in plan[field] if r['segment'] in target_ids]
                        if field=='cuts' and {r['segment'] for r in patches}!=target_ids:
                            raise ValueError('请提交所有点名段的剪点')
                        keep=[r for r in baseline.get(field,[]) if r['segment'] not in target_ids]
                        plan[field]=sorted(keep+patches,key=lambda r:source_ids.index(r['segment']))
                    if windows:
                        cutwindows.inherit_effects(baseline, plan, windows, source_ids)
                # Visual review cannot establish where the recorded line ends.
                # Build protected spans from the assembled sources, including an omitted dialogue segment.
                if any(c["segment"] not in clips for c in plan["cuts"]):
                    raise ValueError("剪辑表包含其他集的分段")
                cut_order = [source_ids.index(c["segment"]) for c in plan["cuts"]]
                if cut_order != sorted(cut_order):
                    raise ValueError("剪辑表与剧本段序不符")
                adjusted = []
                for sid in source_ids:
                    if sid in protected and not local_edit:
                        adjusted.append(dict(segment=sid, start=0, end=protected[sid], speed=1, note="保留采用剧本对白及连续原声"))
                    else:
                        adjusted.extend(c for c in plan["cuts"] if c["segment"] == sid)
                plan = dict(plan, cuts=adjusted, dialogueDurations=protected)
                if windows and baseline:
                    cutwindows.check_plan(baseline, plan, windows, target_ids)
                check_plan({k:plan[k] for k in PLAN["properties"]}, {
                    sid:dict(c, review=dict(usableStart=0, usableEnd=protected[sid])) if sid in protected else c
                    for sid,c in clips.items()})
                if retry_finding:
                    for field in ('captionStyle', 'captions', 'baseGain', 'exactTiming'):
                        if field in baseline:
                            plan[field] = baseline[field]
                if retry_finding and not local_edit:
                    locked = {}
                    for cut, rendered in zip(baseline['cuts'], previous_timeline, strict=True):
                        if cut['segment'] not in target_ids:
                            locked.setdefault(cut['segment'], []).append({k:rendered[k] for k in ('src0','src1','fx')})
                    plan['lockedClips'] = locked
                    for field in ('cutaways','reframes'):
                        if field not in plan and field in baseline:
                            plan[field] = baseline[field]
                if is_revision or local_edit:
                    source_frames = {sid:round(s["rough_t1"]*30)-round(s["rough_t0"]*30) for sid,s in zip(source_ids,segments)}
                if local_edit:
                    check_picture_edits(plan, source_frames)
                    old, new = executable(baseline), executable(plan)
                    if all(old[k] == new[k] for k in ("cuts", "cutaways", "reframes")):
                        reason = dict(summary=plan["summary"], notes=[c["note"] for c in plan["cuts"] if belongs(c, opened)])
                        write_atomic(explanation, canonical(dict(stamp=stamp, explanation=reason, selection=slot)))
                        return RetainedPicture(reason)
                if is_revision:
                    check_revision(plan, baseline, previous_timeline, source_frames)
                if hold_revision:
                    check_hold_revision(adjusted, hold_revision)
                    if plan["musicBreaks"]:
                        raise ValueError("本次只收紧停顿，保留原配乐安排")
                    plan["exactTiming"] = source_ids
                    plan["baseGain"] = hold_revision["bgmGain"]
                missing = (required or set(source_ids)).difference(c["segment"] for c in adjusted)
                if missing:
                    raise ValueError("剪辑表漏掉采用剧本分段：" + "、".join(sorted(missing)))
                seconds = fsum((c["end"]-c["start"])/c["speed"] for c in plan["cuts"]) + outro_seconds
                if min_seconds > 0 and round(seconds, 9) < min_seconds:
                    raise ValueError(f"含片尾预计 {seconds:.3f} 秒，成片至少需要 {min_seconds} 秒。请从已有素材中保留有价值的表演。")
                break
            except (ValueError, ValidationError) as exc:
                if attempt:
                    raise ValueError(str(exc)[:500]) from exc
                req = replace(req, run_id=req.run_id+"-edit",
                              prompt=req.prompt+"\n上一版剪辑表："+json.dumps(plan,ensure_ascii=False)+"\n"+str(exc))
    keep_previous_reply(path)
    write_atomic(path, canonical(dict(stamp=stamp,plan=plan,selection=slot)))
    return plan


def feedback_sheet(movie, window, path):
    from PIL import Image, ImageDraw
    from .filmedit import probe
    duration = float(probe(movie)["format"]["duration"])
    if window["start"] >= duration or window["end"] > duration + .05:
        raise ValueError("反馈验收区间超出成片，无法核对指定画面")
    start, end = max(0, window["start"]-.5), min(duration, window["end"]+.5)
    rate = min(8, 16/(end-start))
    w, h = 256, 320
    vf = (f"fps={rate},scale={w}:{h}:force_original_aspect_ratio=decrease,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")
    frames = subprocess.check_output(["ffmpeg","-nostdin","-v","error","-ss",str(start),"-i",str(movie),
        "-t",str(end-start),"-vf",vf,"-frames:v","16","-an","-f","rawvideo","-pix_fmt","rgb24","pipe:1"],timeout=90)
    stride = w*h*3
    count = len(frames)//stride
    if not count:
        raise ValueError("反馈指定位置未取到实际画面")
    sheet = Image.new("RGB",(4*w, ((count+3)//4)*(h+20)))
    draw = ImageDraw.Draw(sheet)
    for i in range(count):
        x,y = i%4*w, i//4*(h+20)
        sheet.paste(Image.frombytes("RGB", (w,h), frames[i*stride:(i+1)*stride]), (x,y))
        draw.text((x+3,y+h), f"{start+i/rate:.2f}s", fill="white")
    from .finecutmedia import generating
    with generating(path):
        sheet.save(path, quality=90)


class FinecutRevisionPending(Exception):
    """The expert named a further edit. The next scheduler pass continues that edit."""


class FeedbackMismatch(ValueError):
    def __init__(self, message, *, revisions=None, independent_review=None):
        super().__init__(message)
        self.revisions = list(revisions) if revisions else None
        self.independent_review = independent_review


def reviewed_execution(work, plan, timeline, indices):
    """Use the final render instructions, including director overrides after planning."""
    from .videoreview import executed_edit
    request = work/"request.json"
    inputs = json.loads(request.read_bytes()) if request.is_file() else {"clips":[]}
    edit_path = work/"edit.json"
    edit = json.loads(edit_path.read_bytes()) if edit_path.is_file() else {}
    cuts = edit.get("clips") or plan["cuts"]
    if [c.get("segment") for c in cuts] != [c["segment"] for c in plan["cuts"]]:
        cuts = plan["cuts"]
        edit = {}
    result = executed_edit(inputs, cuts, timeline, indices)
    if result["gain"] is None:
        result["gain"] = edit.get("gain")
    for key in ("cutaways","reframes"):
        rows = [r for r in edit.get(key, []) if any(
            r["segment"] == c["segment"] and r["start"] < c["end"] and r["end"] > c["start"]
            for c in result["clips"])]
        if rows:
            result[key] = rows
    return result


def verify_feedback(data, delivery, work, before, candidate, feedback, plan):
    from .filmedit import script_material
    executor, slot, connection, root = episode_expert(data, delivery, "review", "finecut")
    script, _ = script_material(root)
    review = work/"反馈验收"
    review.mkdir(exist_ok=True)
    images = []
    for i, check in enumerate(plan["visualChecks"]):
        for label, movie, window in (("旧版",before,check["before"]), ("新版",candidate,check["after"])):
            if label == "旧版" and not movie.is_file():
                continue
            path = review/f"{i+1}-{label}.jpg"
            feedback_sheet(movie, window, path)
            images.append(path)
    timeline = json.loads((work/"timeline.json").read_bytes())
    indices = [i for i,t in enumerate(timeline["clips"]) if any(
        t["out0"] <= check["after"]["end"]+.5 and t["out1"] >= check["after"]["start"]-.5
        for check in plan["visualChecks"])]
    targets = {plan["cuts"][i]["segment"] for i in indices}
    execution = reviewed_execution(work, plan, timeline, indices)
    script_context = [s for s in script.get("shootingSegments", []) if s["id"] in targets] or script.get("scenes", [])
    schema = obj(passed={"type":"boolean"}, finding=STRING)
    prompt = ("独立验收成片。以下是导演原话及从 MP4 解码的前后连续画面。以导演原话为准，逐条判断每项要求。核对送审区间与原话是否一致，擅自扩大、漏改、改错位置均不通过。按图片顺序和标注秒数逐项检查原话所指的问题，"
              "核对给出的区间是否覆盖导演所指时间及前后衔接。以新版中实际可见的结果判断。"
              "换了构图不等于问题解决。避免露出错误状态可以解决跳变，但若原话要求展现某个动作或状态，须真能看到。"
              "未满足、画面不清、检查错位置、或缺少证据时 passed=false。finding 写明秒数、可见状态和仍待处理之处。"
              "采用剧本要求：" + json.dumps(script_context,ensure_ascii=False) + "\n导演原话：" + feedback + "。图片顺序：" + "、".join(p.name for p in images))
    (review/"expert").mkdir(exist_ok=True)
    from .videoreview import finecut_decision_schema, media_verdict
    step("独立评审正在核对修改前后的成片")
    verdict=media_verdict(data,delivery,'review','finecut_feedback',review,prompt,schema,images)['result']
    if not verdict["finding"].strip():
        raise ValueError("成片反馈验收缺少具体画面依据")
    keep_previous_reply(review/"result.json")
    write_atomic(review/"result.json", canonical(dict(feedback=feedback, selection=slot, **verdict)))
    expert_exec, expert_slot, _, _ = episode_expert(data, delivery, "expert", "finecut")
    expert_images = images if supports_images(expert_exec, expert_slot.get("model")) else []
    step("专家 AI 正在根据独立验收意见决定是否返修剪辑")
    expert_decision = media_verdict(
        data, delivery, "expert", "finecut_decision", review/"expert",
        "你是本集精剪最终拍板专家。核对本次局部修改及相邻接点，参考独审的实际结论。"
        "请对照导演反馈" + ("与附带的修改前后采样画面" if expert_images else "") + "独立评定："
        "若导演核心修改目标已实质达成、独审只是过度挑刺，你有权拒绝返修、选 adopt 继续进入成片复核并说明驳回理由；"
        "确未满足导演核心要求时选 revise，只写明你独立认定的剪点改法，并在 revisions 数组逐项填成片时间（start/end 秒）或明确段号（segment）及改法（change），不把未采纳的独审意见拼入理由。"
        + json.dumps(dict(feedback=feedback, execution=execution, independentReview=verdict), ensure_ascii=False),
        finecut_decision_schema(["revise", "adopt"], sorted(targets) or None),
        expert_images,
    )["result"]
    write_atomic(review/"expert-decision.json", canonical(expert_decision))
    if expert_decision["action"] == "revise":
        raise FeedbackMismatch(
            "专家决定按反馈返修成片：" + expert_decision["reason"],
            revisions=expert_decision.get("revisions"),
            independent_review=verdict,
        )
    return dict(review=verdict,decision=expert_decision,scope=sorted(targets))


def bind_reviewed_cuts(data, delivery, work, retry, segment_ids):
    """Persist the reviewed plan, timing and dispatch together before another render replaces them."""
    if 'reviewedPlan' in retry:
        return retry
    plan = json.loads((work/'expert-plan.json').read_bytes())['plan']
    if executable(plan) != retry['未通过的剪辑安排']:
        raise ValueError('专家退回的成片与当前剪辑表版本不一致')
    clips = json.loads((work/'timeline.json').read_bytes())['clips']
    spans = [(c['segment'], t['out0'], t['out1']) for c,t in zip(plan['cuts'],clips,strict=True)]
    # Older receipts appended the independent review after the expert's final instructions.
    instruction = retry['验收意见'].partition('；独审：')[0]
    from .filmedit import replan_targets, resolve_structured_revisions
    if retry.get('revisions'):
        targets = resolve_structured_revisions(retry['revisions'], segment_ids, spans)
    else:
        targets = replan_targets(data, delivery, work, instruction, segment_ids, spans=spans)
    return dict(retry, 验收意见=instruction, reviewedPlan=plan, reviewedTimeline=clips, targetSegments=targets)


def review_retained_picture(data, delivery, work, movie, retry, explanation):
    from .videoreview import finecut_decision_schema, media_verdict, STORY_REVIEW
    from .storage import file_sha256

    folder = work / "保留画面裁决"
    folder.mkdir(exist_ok=True)
    executor, slot, _, _ = episode_expert(data, delivery, "expert", "finecut")
    targets = retry["targetSegments"]
    evidence = dict(video=file_sha256(movie), revisions=retry.get("revisions"), reason=retry["验收意见"],
                    independentReview=retry.get("independentReview"), editor=explanation,
                    execution=reviewed_execution(work, retry["reviewedPlan"], dict(clips=retry["reviewedTimeline"]), retry["targetCuts"]),
                    cuts=[retry["reviewedPlan"]["cuts"][i] for i in retry["targetCuts"]])
    images = []
    if supports_images(executor, slot.get("model")):
        for i in retry["targetCuts"]:
            row = retry["reviewedTimeline"][i]
            path = folder / f"原镜头-{i+1}.jpg"
            feedback_sheet(movie, dict(start=row["out0"], end=row["out1"]), path)
            images.append(path)
    result = media_verdict(data, delivery, "expert", "finecut_decision", folder,
        "你是精剪拍板专家。" + STORY_REVIEW + "本次剪辑师交回的剪点、取景和换画面均未改变。请核对实际剪点、成片时间、原意见和保留理由。音频未试听。"
        "可以保留就选 adopt 并解释；仍须修改时选 revise，给出可执行的不同改法，"
        "在 revisions 逐项填写原成片时间或段号和改法，限本次镜头及实际接点。"
        + json.dumps(evidence, ensure_ascii=False), finecut_decision_schema(["adopt", "revise"], targets), images)["result"]
    if result["action"] == "revise":
        raise FeedbackMismatch(result["reason"], revisions=result.get("revisions"),
                               independent_review=retry.get("independentReview"))
    return dict(video=evidence["video"], review=retry.get("independentReview"), decision=result,
                retainedPicture=explanation)


def render(data, delivery, inputs, changes, output):
    from . import cuthistory
    from .effectiveversions import LIMIT, capped_cut, cut_edition, cut_ledger
    from .videoreview import accept_last_cut
    work = output.parent/"精剪过程"
    work.mkdir(exist_ok=True)
    policy = episode_editing_policy(data, delivery)
    request = dict(clips=[dict(c, file=str(data/c["video"])) for c in inputs["clips"]],
                   bgm=str(data/inputs["bgm"]), bgmSha256=inputs["bgmSha256"],
                   includeBrandOutro=policy["includeBrandOutro"])
    if inputs.get("musicState") == "backup":
        if director_enabled_score(work, inputs):
            inputs = dict(inputs, musicState="enabled")
        else:
            request["musicState"] = "backup"
    from .filmedit import status
    recovery_path = work/"局部返修交接.json"
    scoped = json.loads(recovery_path.read_bytes()) if recovery_path.is_file() else {}
    hold_revision = scoped if scoped and scoped["revision"] == status(output.parent).get("revision") else None
    if scoped and scoped.get("inputSha256") == sha256_bytes(canonical(
            json.loads((output.parent/"inputs.json").read_bytes()))):
        request["preserveSourceFrame"] = True
    write_atomic(work/"request.json", canonical(request))
    # Keep the plan of the last published movie across blocked or interrupted attempts.
    from .storage import file_sha256
    published = status(output.parent).get("published")
    previous = work/"published-plan.json"
    saved = json.loads(previous.read_bytes()) if previous.is_file() else {}
    baseline = saved.get("plan")
    if published and saved.get("revision") != published and (work/"expert-plan.json").is_file():
        baseline = json.loads((work/"expert-plan.json").read_bytes())["plan"]
        timeline_path = work/"timeline.json"
        timeline = json.loads(timeline_path.read_bytes())["clips"] if timeline_path.is_file() else []
        saved = dict(revision=published, plan=baseline, timeline=timeline)
        write_atomic(previous, canonical(saved))
    from .finecutmedia import recipe
    frozen = recipe(work) if published else {}
    if frozen:
        baseline = frozen["expert"]["plan"]
        saved = dict(revision=published, plan=baseline, timeline=frozen["timeline"]["clips"])
    pending = changes
    if published:
        input_hash = file_sha256(output.parent/"inputs.json")
        for n in range(len(changes), -1, -1):
            if sha256_bytes(canonical([input_hash,changes[:n]])) == published:
                pending = changes[n:]
                break
    audio_ops=[op for change in pending for op in change['edits']]
    if published and audio_ops and all(op['action'] in ('source_db','bgm_db') for op in audio_ops):
        from .filmedit import operations
        audio_ops=operations(audio_ops,{c['segment'] for c in inputs['clips']}, stored=True)
        timeline=frozen['timeline'] if frozen else json.loads((work/'timeline.json').read_bytes())
        edit=frozen['edit'] if frozen else json.loads((work/'edit.json').read_bytes())
        from .cutwindows import remix_gains
        segments = (frozen or {}).get("segments", {})
        if not frozen and (work/"segments.json").is_file():
            segments = json.loads((work/"segments.json").read_bytes())
        updated, intervals = remix_gains(inputs, timeline, edit, segments.get("segments", []), audio_ops)
        if request.get("musicState") == "backup":
            updated["music"] = []
            updated["events"] = [e for e in updated.get("events", []) if e.get("kind") not in ("music_start", "music_stop")]
        gain=timeline.get('bgm_gain_db',edit['gain'])
        for op in audio_ops:
            if op['action']=='bgm_db':gain=op['value']
        folder=work/'音量调整'
        folder.mkdir(exist_ok=True)
        request=dict(movie=str(output.with_name('final.mp4')),sourceAudio=str(work/'cut_raw.mov'),bgm=str(data/inputs['bgm']),
                     bodySeconds=timeline['total'],music=updated['music'],sfx=timeline.get('sfx',[]),gain=gain,gainWindows=intervals)
        if frozen:request['recipe']=frozen
        write_atomic(folder/'request.json',canonical(request))
        run_skill('remix',folder)
        result=json.loads((folder/'result.json').read_bytes())
        if not result['videoPacketsUnchanged']:raise ValueError('重混视频数据不同')
        os.replace(folder/'remixed.mp4',output)
        write_atomic(work/'timeline.json',canonical(dict(updated,bgm_gain_db=gain)))
        return result
    step("工作台正在检查原片与配乐")
    run_skill("prepare", work)
    feedback = "\n".join(change["text"] for change in pending if any(op["action"]=="replan" for op in change["edits"]))
    finding = None
    revision = sha256_bytes(canonical([inputs, changes, policy, hold_revision]))
    feedback_path = work / "专家续修.json"
    state = json.loads(feedback_path.read_bytes()) if feedback_path.is_file() else {}
    state = state if state.get('revision') == revision else {}
    retry = state.get('retry')
    segment_ids = [clip['segment'] for clip in inputs['clips']]
    receipt = work / "待核验成片.json"

    def render_stamp(plan):
        render_inputs = [inputs, changes, plan, policy]
        if request.get("preserveSourceFrame"):
            render_inputs.append("preserveSourceFrame")
        return sha256_bytes(canonical(render_inputs))

    def handoff(plan, exc, digest):
        rejected = dict(验收意见=str(exc), 未通过的剪辑安排=executable(plan), reviewedVideo=digest)
        if exc.revisions:
            rejected["revisions"] = exc.revisions
        if exc.independent_review:
            rejected["independentReview"] = exc.independent_review
        following = bind_reviewed_cuts(data, delivery, work, rejected, segment_ids)
        if exc.revisions and not feedback and not hold_revision:
            following["targetCuts"] = selected_cuts(following, retry)
            if retry:
                following["originalSegments"] = retry.get("originalSegments", retry["targetSegments"])
        elif retry and set(following["targetSegments"]) - set(retry["targetSegments"]):
            raise ValueError("复核意见超出本次局部返修范围：" + str(exc)) from exc
        updated = dict(revision=revision, round=state.get("round", 0) + 1, retry=following)
        write_atomic(feedback_path, canonical(updated))
        return updated, following

    if retry and 'reviewedPlan' not in retry:
        retry = bind_reviewed_cuts(data, delivery, work, retry, segment_ids)
        state = dict(state, retry=retry)
        write_atomic(feedback_path, canonical(state))
    if retry and "reviewedVideo" not in retry and not feedback and not hold_revision:
        recovered = saved_local_decision(work, state, render_stamp)
        if recovered:
            plan, result, independent, digest = recovered
            decision = FeedbackMismatch(result["reason"], revisions=result.get("revisions"), independent_review=independent)
            state, retry = handoff(plan, decision, digest)
        elif retry.get("revisions"):
            retry["targetCuts"] = selected_cuts(retry)
    if retry and retry.get("reviewedVideo"):
        reviewed_id = render_stamp(retry["reviewedPlan"])
        cuthistory.preserve_reviewed_cut(work, retry, reviewed_id, revision, changes)
        cuthistory.reconcile_reviewed_plans(work, revision, reviewed_id, retry["reviewedVideo"])
    min_seconds = episode_min_final_seconds(data, delivery)
    for attempt in range(2):
        capped = capped_cut(work, revision)
        previous_timeline = saved.get("timeline")
        if retry:
            baseline = retry['reviewedPlan']
            previous_timeline = retry['reviewedTimeline']
        reuse_scoped = False
        if hold_revision and not retry and published == hold_revision["revision"] and baseline:
            try:
                check_hold_revision(baseline["cuts"], hold_revision)
                reuse_scoped = True
            except ValueError:
                pass  # Published cuts predate this local repair.
        if capped:
            current = work / "expert-plan.json"
            prior_plan = json.loads(current.read_bytes())["plan"] if current.is_file() else None
            plan = cuthistory.plan_at_limit(output.parent, capped, render_stamp, baseline, prior_plan)
        elif reuse_scoped or (baseline and not feedback and not hold_revision and not retry):
            plan = baseline
        else:
            plan = editing_plan(data, delivery, work, inputs, changes, baseline, previous_timeline, retry, **({"pending_changes":pending} if pending!=changes else {}),
                                **({"hold_revision": hold_revision} if hold_revision else {}))
        retained = plan if isinstance(plan, RetainedPicture) else None
        if retained:
            plan = baseline
        stamp = render_stamp(plan)
        from .expertrules import media_item
        number = None
        if not retained:
            # Render receipts identify the full manuscript. Count the picture
            # independently of prose, cue annotations and inherited shot locks.
            picture = executable(plan)
            picture.update(captions=plan.get("captions", []), captionStyle=plan.get("captionStyle", "brand"),
                           gain=plan.get("baseGain", -7), exactTiming=plan.get("exactTiming", []))
            number = cut_edition(work, revision, 'plan', stamp, picture_key=sha256_bytes(canonical(picture)))
            cuthistory.lock_plan(output.parent, stamp, revision, number, plan, changes)
            editions = cut_ledger(work, revision)
            ref = editions["plan"][number-1]
            media_item(data, delivery, 'finecut', 'plan', ref, '13 剪辑稿',
                       **({"number": number} if "originalPlans" in editions else {}))
        encoded = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
        movie = work/encoded.get("file", "")
        if retained and retry.get("reviewedVideo", encoded.get("sha256")) != encoded.get("sha256"):
            raise ValueError("当前候选片和专家所审成片不一致")
        if not (encoded.get("plan")==stamp and movie.resolve().is_relative_to(work.resolve())
                and movie.is_file() and file_sha256(movie)==encoded.get("sha256")):
            if retained:
                raise ValueError("保留画面裁决所需的候选片与原剪辑表不符")
            movie = render_plan(work, plan, changes, min_seconds)
            encoded = dict(plan=stamp, file=str(movie.relative_to(work)), sha256=file_sha256(movie))
            write_atomic(receipt, canonical(encoded))
        digest = encoded["sha256"]
        cuthistory.save(output.parent, movie, digest=digest)
        if not retained:
            cuthistory.lock_candidate(work, digest, stamp)
        if (capped and retry and retry.get("reviewedVideo") == digest
                and render_stamp(retry["reviewedPlan"]) == stamp):
            finding = accept_last_cut(data, delivery, movie, work, revision, min_seconds,
                                      retry["验收意见"], retry.get("revisions"), retry.get("independentReview"))
            break
        try:
            if retained:
                finding = review_retained_picture(data, delivery, work, movie, retry, retained.explanation)
                break
            has_published = bool(published and output.with_name("final.mp4").is_file())
            feedback_result = verify_feedback(data, delivery, work, output.with_name("final.mp4"), movie, feedback, plan) if (feedback and has_published) else None
            if feedback_result:
                from .videoreview import validate_movie_delivery
                validate_movie_delivery(movie, min_seconds, True)
                cut_edition(work, revision, 'movie', file_sha256(movie))
                media_item(data, delivery, 'finecut', 'movie', file_sha256(movie), '13 候选成片')
                finding=dict(video=file_sha256(movie),inheritedFrom=published,localAcceptance=feedback_result)
                break
            from .videoreview import verify_movie
            from .filmedit import script_material
            _, _, _, root = episode_expert(data, delivery, "create", "finecut")
            script, _ = script_material(root)
            affected={op['segment'] for change in pending for op in change['edits'] if op['segment']}
            if hold_revision:affected.add(hold_revision['segment'])
            if retry:
                affected = set(retry['targetSegments'])
            local={}
            review_cuts = plan["cuts"]
            timeline_path = work/"timeline.json"
            executed = json.loads(timeline_path.read_bytes()) if timeline_path.is_file() else {}
            indices = list(range(len(review_cuts)))
            if affected and (baseline or has_published):
                timeline=executed['clips']
                indices = [i for i, cut in enumerate(plan["cuts"]) if cut["segment"] in affected]
                if retry and plan.get("reviewCuts"):
                    indices = plan["reviewCuts"]
                    local["本次返修要求"] = retry.get("revisions")
                review_cuts = [plan["cuts"][i] for i in indices]
                local["reviewWindows"] = [dict(start=timeline[i]["out0"], end=timeline[i]["out1"]) for i in indices]
                affected = {c["segment"] for c in review_cuts}
                script={'shootingSegments':[r for r in script.get('shootingSegments',[]) if r['id'] in affected]}
            if len(executed.get("clips", [])) == len(plan["cuts"]):
                local["execution"] = reviewed_execution(work, plan, executed, indices)
            finding = verify_movie(
                data,
                delivery,
                movie,
                work/"成片复核",
                dict(
                    script=script,
                    cuts=review_cuts,
                    **local,
                    protectedDialogue=sorted(plan.get("dialogueDurations") or []),
                    projectEditingPolicy=policy,
                    feedback=feedback_result,
                    **({"已审核候选片的局部返修": hold_revision} if hold_revision else {}),
                    cutRevision=revision, minFinalSeconds=min_seconds, requireAudio=True,
                ),
            )

            break
        except FeedbackMismatch as exc:
            cuthistory.save(output.parent, movie, "需返修", str(exc), digest=digest, plan_id=stamp,
                            review=dict(review=exc.independent_review, decision=dict(
                                action="revise", reason=str(exc), revisions=exc.revisions)))
            if number == LIMIT:
                finding = accept_last_cut(data, delivery, movie, work, revision, min_seconds,
                                          str(exc), exc.revisions, exc.independent_review)
                break
            baseline=plan
            state, retry = handoff(plan, exc, digest)
            if attempt:
                raise FinecutRevisionPending(str(exc)) from exc

    if retry and isinstance(finding, dict) and finding.get("effectiveCount") == LIMIT:
        finding.setdefault("remainingIssues", dict(reason=retry["验收意见"], revisions=retry.get("revisions")))
    cuthistory.save(output.parent, movie, "待交片", cuthistory.note_for(finding),
                    digest=digest, plan_id=stamp, review=finding)
    from .finecutmedia import generating
    with generating(output):
        os.replace(movie, output)
    timeline_path = work/"timeline.json"
    timeline = json.loads(timeline_path.read_bytes())
    timeline["outputs"] = [str(output.with_name("final.mp4"))]
    write_atomic(timeline_path, canonical(timeline))
    if hold_revision and published == hold_revision["revision"]:
        write_atomic(previous, canonical(dict(revision=published, plan=plan, timeline=timeline["clips"])))
    return finding


def render_plan(work, plan, changes, min_final_seconds=MIN_FINAL_SECONDS):
    from .filmedit import check_dialogue_changes, operations
    from .cutwindows import set_gain
    cuts = [dict(c, source_db=0) for c in plan["cuts"]]
    protected = plan["dialogueDurations"]
    check_dialogue_changes(changes, protected)
    gain = plan.get("baseGain", -7)
    timing = set(protected).union(plan.get("exactTiming", ()))
    for change in changes:
        for op in operations(change["edits"], {c["segment"] for c in cuts}, stored=True):
            action, val, sid = op["action"], op["value"], op["segment"]
            items = [c for c in cuts if c["segment"] == sid]
            if action == "restore_dialogue":
                for c in items:
                    c["source_db"] = 0
                    c.pop("sourceGainWindows", None)
                continue
            if action == "replan":
                continue
            if sid in protected and action in ("set_start","set_end","trim_head","trim_tail","speed"):
                continue
            if action == "bgm_db":
                gain = val
            elif action == "source_db":
                for c in items:
                    set_gain(c, op)
            elif action == "speed":
                for c in items:
                    c[action] = val
            else:
                timing.add(sid)
                if action == "set_start": items[0]["start"] = val
                elif action == "trim_head": items[0]["start"] += val
                elif action == "set_end": items[-1]["end"] = val
                elif action == "trim_tail": items[-1]["end"] -= val
    write_atomic(work/"edit.json", canonical(dict(clips=cuts, lockedClips=plan.get("lockedClips", {}), gain=gain, timingEdits=sorted(timing), dialogueDurations=protected,
                                                 cutaways=plan.get("cutaways", []), reframes=plan.get("reframes", []), events=plan["events"], musicBreaks=plan["musicBreaks"],
                                                 captionStyle=plan.get("captionStyle", "brand"), captions=plan.get("captions", []),
                                                 minFinalSeconds=min_final_seconds, summary=plan["summary"])))
    step("工作台正在编码成片")
    run_skill("finish", work)
    return Path(json.loads((work/"timeline.json").read_bytes())["outputs"][0])
