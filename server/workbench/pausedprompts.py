"""Opt a paused first draft into reviewed, versioned prompt inputs without dispatching it."""
import json

from . import roleassembly, segmentwriting, videogroups
from .db import dumps, transaction
from .errors import Conflict, Rejected, row
from .storage import canonical, sha256_bytes


def prepare(wb, db, run_id, standard, reviewed):
    """Build a preview from the original frozen references. No writes or model calls."""
    run = row(db, "SELECT * FROM run WHERE id=?",run_id)
    task = row(db, "SELECT * FROM task WHERE id=?",run["task_id"])
    eid = task["episode_id"]
    latest = row(db, "SELECT * FROM continuous_run WHERE episode_id=? ORDER BY rowid DESC LIMIT 1",eid)
    if (latest["state"]!="paused" or not latest["pause_requested"] or run["status"]!="queued"
            or task["state"]!="queued" or task["stage"]!="prompts" or run["purpose"]!="create"
            or run_id not in json.loads(latest["cursor"]).get("ownedRuns",[])
            or run["base_version_id"] or wb._adopted_content(db,eid,"prompts")):
        raise Conflict("只能处理导演暂停、尚无采用稿的首次分段写稿")
    if videogroups.snapshot(wb,db,run_id):
        raise Conflict("本轮已有分组或修正记录，请核对已存进度")
    manifest,digest = wb.store.load_manifest(run["manifest_relpath"])
    progress = row(db,"SELECT * FROM prompt_segment_progress WHERE run_id=?",run_id)
    if digest!=run["input_hash"] or segmentwriting.checkpoint_basis(manifest["inputs"])!=progress["basis"]:
        raise Conflict("原始回包与本轮输入不一致")
    entries = wb.store.manifest_texts(manifest)
    values = {e["role"]:e for e in entries}
    plan = json.loads(values["plan_layout"]["text"])
    specs = json.loads(values["prompt_scaffold"]["text"])
    layouts = {s["id"]:s for s in plan["layout"]["segments"]}
    old = {sid:json.loads(text) for sid,text in db.execute(
        "SELECT segment,fields FROM prompt_segment_result WHERE task_id=? AND basis=?",(task["id"],progress["basis"]))}
    if not old or set(old)!=set(reviewed) or set(layouts)!=set(specs) or len(layouts)!=progress["total"]:
        raise Conflict("已保存段与复核清单不一致")
    originals=segmentwriting._input_keys(entries,old)
    for sid,spec in specs.items():
        if spec["prompt_format"]!="h3_official" or layouts[sid]["strategy"]!="flex":
            raise Rejected("本次原稿导入仅支持全能参考 H3")
        windows = [s for s in plan["shots"] if s["segment"]==sid]
        refs = spec["refs"]
        for ref in refs:
            ref["sha256"] = row(db,"SELECT sha256 FROM asset_version WHERE id=?",ref["assetVersionId"])["sha256"]
        labels = {r["role"]:r["label"] for r in spec.get("fixedRoles",[])}
        visible = {role.casefold() for w in windows for role in w.get("visibleRoles",())}
        if (visible & standard["roles"].keys()) - labels.keys():
            raise Rejected(f"{sid} 原稿缺少出镜角色的基准绑定")
        scopes = {key:[w["id"] for w in windows if key in {k.casefold() for k in w.get("visibleRoles",())}]
                  for key in labels}
        for key,label in labels.items():
            if not scopes[key] or set(scopes[key])!=set(next(r for r in refs if r["label"]==label)["shots"]):
                raise Rejected(f"{sid} 请核对 {key} 出镜窗口与原图范围")
        roles=roleassembly.standards_for(standard,labels,scopes,False)
        spec.update(fixedRoles=roles,assembly=roleassembly.scaffold(roles,refs,windows))
        if sid not in old:
            continue
        fields=old[sid]
        original=fields["segments"][sid]
        source=reviewed[sid]
        if fields.get("_segmentInput")!=originals[sid] or source["digest"]!=sha256_bytes(canonical(original)):
            raise Conflict(f"{sid} 原稿或输入有变动")
        restored = roleassembly.restore(original,spec,source)
        spec["restoredDigest"]=sha256_bytes(canonical(restored))
        fields["segments"][sid]=restored
        segmentwriting.validate_entry(wb,db,eid,fields,spec,layouts[sid],windows,plan.get("videoProfile"))
    changed={"characterStandard":standard,"prompt_scaffold":specs}
    if "cast_bindings" in values:
        cast=json.loads(values["cast_bindings"]["text"])
        for info in cast.get("fixedStandards",{}).values():
            rec=standard["roles"][info["id"]]
            info.update(text=rec["video_zh"],detail=rec["zh"],en=rec["video_en"],paired=True,
                        version=rec["video_zh_version"],imageSha=rec["sha256"],pairs=standard["pair_rules"])
        changed["cast_bindings"]=cast
    payloads={}
    for role,obj in changed.items():
        data=(json.dumps(obj,ensure_ascii=False,indent=2)+"\n").encode() if role=="characterStandard" else canonical(obj)
        sha=sha256_bytes(data)
        values[role].update(text=data.decode(),sha256=sha)
        payloads[sha]=data
    inputs=[{k:v for k,v in e.items() if k!="text"} for e in entries]
    snapshot=dict(inputs=inputs,previousProgress=dict(progress),prompt_scaffold=values["prompt_scaffold"]["sha256"],
                  plan_layout=values["plan_layout"]["sha256"])
    basis=segmentwriting.checkpoint_basis(inputs)
    for sid,key in segmentwriting._input_keys(entries,old).items():
        old[sid]["_segmentInput"]=key
    return dict(episode=eid,task=task["id"],snapshot=snapshot,basis=basis,fields=old),payloads


def save(wb,run_id,reviewed,expected):
    """Commit the revision pointer, replacement checkpoints and progress together."""
    with transaction(wb.db_path) as db:
        eid=row(db,"SELECT episode_id FROM task JOIN run ON task.id=run.task_id WHERE run.id=?",run_id)["episode_id"]
        src=row(db,"SELECT * FROM episode_source WHERE episode_id=? AND kind='characterStandard'",eid)
        effective=wb._effective_bytes(db,eid,src)
        result,blobs=prepare(wb,db,run_id,json.loads(effective),reviewed)
        if sha256_bytes(canonical(result))!=expected or sha256_bytes(effective) not in blobs:
            raise Conflict("本集版本或原稿与复核结果不同")
        for data in blobs.values():
            wb.store.put_blob(data)
        db.execute("INSERT INTO app_setting VALUES(?,?)",("prompt-resume:"+run_id,dumps(result["snapshot"])))
        for sid,fields in result["fields"].items():
            db.execute("INSERT INTO prompt_segment_result VALUES(?,?,?,?)",(result["task"],result["basis"],sid,dumps(fields)))
        db.execute("UPDATE prompt_segment_progress SET basis=? WHERE run_id=?",(result["basis"],run_id))
    return dict(saved=list(result["fields"]),paused=True)
