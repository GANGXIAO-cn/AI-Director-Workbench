"""A 09 writing decision over complete 08 segments, with reversible shot coordinates."""
import json
from collections import Counter
from . import timeline
from .db import connect, transaction, dumps
from .errors import Rejected
from .storage import canonical, sha256_bytes, write_atomic


def key(eid,vid):
    return "video-group:"+eid+":"+str(vid)


def current(db,eid):
    return db.execute("SELECT a.adopted_version_id,k.spec FROM artifact a JOIN kickoff k ON k.episode_id=a.episode_id "
                      "WHERE a.episode_id=? AND a.stage='plan'",(eid,)).fetchone()


def read(db,eid,board):
    if not board or board.get("generationMap"):
        return board
    item=current(db,eid)
    if not item:
        return board
    profile=json.loads(item[1]).get("videoProfile")
    if not profile:
        return board
    record=db.execute("SELECT value FROM app_setting WHERE key=?",(key(eid,item[0]),)).fetchone()
    if not record:
        return dict(board,videoProfile=profile)
    return project(board,json.loads(record[0])["groups"],profile)


def project(board,groups,profile):
    lay=timeline.layout(board)
    order=[s["id"] for s in lay["segments"]]
    if not all(isinstance(g,list) and g for g in groups) or [s for g in groups for s in g]!=order:
        raise Rejected("生成段须按顺序覆盖每一个完整原段一次")
    originals={s["id"]:s for s in board["segments"]}
    byid={s["id"]:s for s in board["shots"]}
    slots={s["id"]:s for s in lay["segments"]}
    windows,segments,shots={},{},[]
    for n,group in enumerate(groups,1):
        gid=group[0]
        pos=0
        unit=dict(originals[gid],order=n)
        segments[gid]=unit
        windows[gid]=[]
        if len(group)>1:
            unit["purpose"]="；".join(str(originals[k].get("purpose","")) for k in group)
            unit["referenceImages"]=[dict(r,sourceShots=slots[k]["shots"]) for k in group
                                     for r in originals[k].get("referenceImages",[]) if isinstance(r,dict)]
        for sid in group:
            s=slots[sid]
            end=pos+s["duration_ms"]
            coords=[]
            for shot_id in s["shots"]:
                shot=byid[shot_id]
                t=lay["shots"][shot_id]
                coords.append(dict(shot=shot_id,source=shot.get("origin"),startMs=pos+t["seg_start_ms"],
                                   endMs=pos+t["seg_end_ms"],episodeStartMs=t["start_ms"],episodeEndMs=t["end_ms"]))
                shots.append(dict(shot,segment=gid,sourceSegment=sid))
            windows[gid].append(dict(segment=sid,startMs=pos,endMs=end,shots=coords))
            pos=end
        if pos>profile["maxSeconds"]*1000 or pos<profile.get("minSeconds",0)*1000:
            raise Rejected(f"{gid} 需要 {pos/1000:g} 秒，方案允许 {profile.get('minSeconds',0)}–{profile['maxSeconds']} 秒")
    return dict(board,segments=list(segments.values()),shots=shots,rhythmTable="",generationMap=windows,videoProfile=profile)


def matrix(plan,cast):
    if not (plan or {}).get("generationMap"):
        return cast
    source={r["segment"]:r for r in cast["rows"]}
    rows=[]
    for gid,parts in plan["generationMap"].items():
        cells={}
        for part in parts:
            for role,cell in source.get(part["segment"],{}).get("cells",{}).items():
                if role not in cells or cell.get("status")=="ok":
                    cells[role]=cell
        rows.append(dict(source.get(gid,{}),segment=gid,cells=cells))
    return dict(cast,rows=rows)


def script_view(script,plan):
    if not script.get("shootingSegments") or not plan.get("generationMap"):
        return script
    originals={s["id"]:s for s in script["shootingSegments"]}
    result=[]
    for gid,parts in plan["generationMap"].items():
        items=[originals[p["segment"]] for p in parts if p["segment"] in originals]
        if len(items)!=len(parts):
            raise Rejected("剧本与生成段来源不符："+gid)
        record=dict(items[0],id=gid,sourceSegments=items,duration_ms=parts[-1]["endMs"])
        for k in ("action","dialogue","sound","purpose","performance","change"):
            lines=[s[k] for s in items if s.get(k) and (k!="dialogue" or str(s[k]).strip().lower() not in
                   ("无","无对白","无台词","无对话","none","no dialogue","n/a"))]
            if lines or k=="dialogue":
                record[k]="\n".join(str(line) for line in lines)
        for k in ("endState","response","payoff"):
            if k in items[-1]:record[k]=items[-1][k]
        result.append(record)
    return dict(script,shootingSegments=result)


def _capacity_check(slots,scaffold,profile):
    def over(ids):
        refs={r["assetVersionId"]:r["kind"] for k in ids for r in scaffold[k]["refs"]}
        counts=Counter(refs.values())
        if len(ids)>1 and any(slots[k]["strategy"]=="grid" for k in ids):
            return "九宫格需按原段使用"
        for field,count,title in [("maxSeconds",sum(slots[k]["duration_ms"] for k in ids)/1000,"秒"),
                ("maxTotal",len(refs),"份参考"),("maxImages",counts["image"],"张图"),
                ("maxAudios",counts["audio"],"段音频"),("maxVideos",counts["video"],"段视频")]:
            if field in profile and count>profile[field]:
                return f"需要 {count:g} {title}，上限 {profile[field]}"
    return over


def minimum_groups(layout,scaffold,profile):
    """Keep all optimal next cuts, without enumerating full partitions."""
    slots = {s["id"]:s for s in layout}
    ids = list(slots)
    over = _capacity_check(slots,scaffold,profile)
    minimum = profile.get("minSeconds",0)*1000
    n = len(ids)
    cost = {n:0}
    ends = {}
    for start in range(n-1,-1,-1):
        duration = 0
        for stop in range(start+1,n+1):
            problem = over(ids[start:stop])
            if problem:
                if stop == start+1:
                    raise Rejected(ids[start]+" "+problem)
                break
            duration += layout[stop-1]["duration_ms"]
            if duration < minimum or stop not in cost:
                continue
            count = 1+cost[stop]
            if start not in cost or count < cost[start]:
                cost[start] = count
                ends[start] = [stop]
            elif count == cost[start]:
                ends[start].append(stop)
    if 0 not in cost:
        raise Rejected("无法按完整拍摄段同时满足本集最短时长和素材、时长上限，未写入分组")

    # Only present choices reachable on a minimum-length path from the beginning.
    reachable = {0}
    options = {}
    for start,sid in enumerate(ids):
        if start in reachable:
            options[sid] = [ids[stop-1] for stop in ends[start]]
            reachable.update(ends[start])
    groups = []
    start = 0
    while start < n:
        stop = ends[start][-1]
        groups.append(ids[start:stop])
        start = stop
    return groups,options


def _valid_choice(groups,ids,options):
    return (isinstance(groups,list) and all(isinstance(g,list) and g for g in groups)
            and [sid for g in groups for sid in g] == ids
            and all(g[-1] in options.get(g[0],()) for g in groups))


def capacity(groups,layout,scaffold,profile):
    slots={s["id"]:s for s in layout}
    if not isinstance(groups,list) or not all(isinstance(g,list) and g for g in groups) or [
            k for g in groups for k in g]!=list(slots):
        raise Rejected("09 分组未按顺序覆盖全部原段")
    result=[]
    over = _capacity_check(slots,scaffold,profile)
    for group in groups:
        for sid in group:
            problem=over([sid])
            if problem:raise Rejected(sid+" "+problem)
        # Preserve the writer's independent boundaries. Within a proposed group,
        # only commit a cut when the remaining whole segments can also fit.
        minimum = profile.get("minSeconds",0)*1000
        cuts = {len(group):None}
        for start in range(len(group)-1,-1,-1):
            duration = 0
            for stop in range(start+1,len(group)+1):
                if over(group[start:stop]):
                    break
                duration += slots[group[stop-1]]["duration_ms"]
                if duration >= minimum and stop in cuts:
                    cuts[start] = stop
        if 0 not in cuts:
            # Probing individual upper bounds precedes the writer's decision.
            # validate_minimum rejects an infeasible final proposal before saving.
            pending = []
            for sid in group:
                if pending and over(pending+[sid]):
                    result.append(pending)
                    pending=[]
                pending.append(sid)
            result.append(pending)
        else:
            start = 0
            while start < len(group):
                stop = cuts[start]
                result.append(group[start:stop])
                start = stop
    return result


def validate_minimum(groups,slots,profile):
    durations={s["id"]:s["duration_ms"] for s in slots}
    for group in groups:
        if sum(durations[k] for k in group)<profile.get("minSeconds",0)*1000:
            raise Rejected(f"{group[0]} 未达到本集方案最短时长，未写入分组")


def prepare(wb,run,task,manifest,entries):
    from .executors.base import ExecRequest
    from .mediarequests import request_lock,run_call
    prior=frozen_inputs(wb,run,None)
    if prior is not None:
        return prior
    values={e["role"]:e for e in entries}
    layout=json.loads(values["plan_layout"]["text"])
    profile=layout.get("videoProfile") or {}
    if profile.get("grouping")!="natural" or layout.get("generationMap"):
        return entries
    eid=task["episode_id"]
    scaffold=json.loads(values["prompt_scaffold"]["text"])
    slots=layout["layout"]["segments"]
    ids=[s["id"] for s in slots]
    singles=[[sid] for sid in ids]
    # Group by file identity even when the same reference was registered twice.
    hashes={a["id"]:a["sha256"] for a in wb.episode_assets(eid)}
    for item in scaffold.values():
        for ref in item["refs"]:
            ref["assetVersionId"]=hashes.get(ref["assetVersionId"],ref["assetVersionId"])
    happy = profile.get("format")=="happywan"
    if not happy:
        capacity(singles,slots,scaffold,profile)
    with connect(wb.db_path) as db:
        vid=current(db,eid)[0]
        if any(e["role"]=="adopted_plan" and e["name"].startswith("plan:") and e["name"]!="plan:"+vid for e in entries):
            raise Rejected("08 采用版已变化，请按当前分镜起草")
    groupkey=key(eid,vid)
    material=dict(segments=slots,shots=layout["shots"],limits={k:v for k,v in profile.items() if k.startswith(("min","max"))},
                  references={sid:[r["assetVersionId"] for r in scaffold[sid]["refs"]] for sid in ids})
    digest=sha256_bytes(canonical(material))
    work=wb.store.run_dir(run["id"])/"grouping"
    with request_lock(work,"prompt_grouping"):
        with connect(wb.db_path) as db:
            row=db.execute("SELECT value FROM app_setting WHERE key=?",(groupkey,)).fetchone()
        if not row:
            if happy:
                groups,options = minimum_groups(slots,scaffold,profile)
                choose = any(len(stops)>1 for stops in options.values())
            else:
                groups = singles
                choose = len(ids)>1 and len(capacity([ids],slots,scaffold,profile))<len(ids)
            if choose:
                instruction=("你是09写稿人。起草之前，只判断相邻完整拍摄段能否自然合写。只有动作、视线、情绪或道具连续才合写；"
                    "地点跳转、笑点已落或动作过密时分开。可跨相邻场，保留原转场，不以省次数或填满时长为目标。"
                    "按原顺序每段恰好一次，不能拆段，不决定视频取帧，不写正文。groups 为原段编号的二维数组。\n")
                if happy:
                    material = dict(material,minimumGroups=len(groups),allowedEnds=options)
                    instruction = ("你是09写稿人。本集 HappyWan 已按时长和参考素材算出最少条数。"
                        "只在这些等量切法中选择衔接最自然的一种。allowedEnds 列出每个起始段可用的末段（含末段），"
                        "从首段开始，下一条紧接上条末段，恰好写成 minimumGroups 条。"
                        "转场、切换机位、笑点和动作变化都可以保留在同一条内。优先在动作结果清楚、状态易接处切开。"
                        "groups 为原段编号的二维数组，按原顺序每个完整段恰好一次，不写正文，不决定视频取帧。\n")
                schema=dict(type="object",required=["groups"],additionalProperties=False,
                            properties=dict(groups=dict(type="array",items=dict(type="array",items=dict(type="string")))))
                with wb._stage_selection_locks[eid,"create"], transaction(wb.db_path) as db:
                    if db.execute("SELECT status FROM run WHERE id=?",(run["id"],)).fetchone()[0]!="running":
                        raise Rejected("起草已暂停，未派分组")
                    selected=wb._saved_run_slot(db,run,task,manifest)
                    provider=selected["provider"] if selected else run["provider"]
                    cfg=wb.run_connection(provider,selected.get("model"),selected.get("effort")) if selected else manifest.get("executorConnection",{})
                    req=ExecRequest(run["id"],"prompt_grouping","draft",instruction+dumps(material),schema,
                        "ephemeral",work,cfg.get("model",run["requested_model"]),cfg.get("effort",run["requested_effort"]),
                        int(wb.get_setting("executor_timeout",600)),connection=cfg)
                    wb._record_dispatch(db,run["id"],provider,req)
                answer,_=run_call(wb.executors[provider],req)
                proposed = answer.structured.get("groups") if isinstance(answer.structured,dict) else None
                if not happy:
                    groups = capacity(proposed,slots,scaffold,profile)
                elif _valid_choice(proposed,ids,options):
                    groups = proposed
            validate_minimum(groups,slots,profile)
            with transaction(wb.db_path) as db:
                if db.execute("SELECT status FROM run WHERE id=?",(run["id"],)).fetchone()[0]!="running":
                    raise Rejected("起草已暂停，未写入分组")
                if current(db,eid)[0]!=vid:
                    raise Rejected("采用分镜已变化，本轮未派正文")
                db.execute("INSERT OR IGNORE INTO app_setting VALUES(?,?)",(groupkey,dumps(dict(groups=groups,basis=digest))))
        return freeze_inputs(wb,run,task,manifest,entries)


def freeze_inputs(wb, run, task, manifest, entries):
    """Persist blob references for the actual writer inputs, including post-grouping bindings."""
    from .segmentwriting import refresh_retry_inputs
    with connect(wb.db_path) as db:
        fresh = refresh_retry_inputs(wb, db, task, manifest, entries)
    snapshot = {"inputs":[]}
    for entry in fresh:
        if "sha256" not in entry:
            binary = "data" in entry
            entry["sha256"] = wb.store.put_blob(entry["data"] if binary else entry["text"].encode())
            if binary:
                entry["binary"] = True
        if entry["role"] in ("plan_layout", "prompt_scaffold"):
            snapshot[entry["role"]] = entry["sha256"]
        snapshot["inputs"].append({k:v for k,v in entry.items() if k not in ("text","data")})
    write_atomic(wb.store.run_dir(run["id"])/"grouping"/"inputs.json",canonical(snapshot))
    return fresh


def snapshot(wb, db, rid):
    path = wb.store.run_dir(rid)/"grouping"/"inputs.json"
    if path.is_file():
        return json.loads(path.read_bytes())
    saved = db.execute("SELECT value FROM app_setting WHERE key=?", ("prompt-resume:"+rid,)).fetchone()
    return json.loads(saved[0]) if saved else {}


def frozen_inputs(wb, run, fallback):
    with connect(wb.db_path) as db:
        saved = snapshot(wb,db,run["id"])
    return wb.store.manifest_texts(saved) if saved.get("inputs") else fallback


def split_unfinished(wb, run, task, manifest, entries, plan, ids):
    """After a failed shortening attempt, reopen only the affected original boundaries."""
    eid = task["episode_id"]
    minimum = (plan.get("videoProfile") or {}).get("minSeconds",0)*1000
    previous, updated = [], []
    for layout in plan["layout"]["segments"]:
        sid = layout["id"]
        parts = plan["generationMap"][sid]
        group = [p["segment"] for p in parts]
        previous.append(group)
        if sid not in ids:
            updated.append(group)
            continue
        candidates = [i for i in range(1,len(parts)) if minimum<=parts[i]["startMs"]<=parts[-1]["endMs"]-minimum]
        if not candidates:
            raise Rejected(f"{sid} 精简后仍超字数，原段边界无法满足最短时长")
        boundary = min(candidates,key=lambda i:abs(2*parts[i]["startMs"]-parts[-1]["endMs"]))
        updated.extend((group[:boundary],group[boundary:]))
    if updated == previous:
        raise Rejected("当前原段无法再沿原段边界拆分")
    with transaction(wb.db_path) as db:
        if db.execute("SELECT status FROM run WHERE id=?",(run["id"],)).fetchone()[0]!="running":
            return
        adopted = db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='prompts'",(eid,)).fetchone()
        if adopted and adopted[0]:
            raise Rejected("本集已有采用提示词，不能重分已采用段")
        groupkey = key(eid,current(db,eid)[0])
        row = db.execute("SELECT value FROM app_setting WHERE key=?",(groupkey,)).fetchone()
        record = json.loads(row[0]) if row else {}
        if record.get("groups") != previous:
            raise Rejected("原分组已改变，保留已完成稿")
        record["groups"] = updated
        db.execute("UPDATE app_setting SET value=? WHERE key=?",(dumps(record),groupkey))
    return freeze_inputs(wb,run,task,manifest,entries)
