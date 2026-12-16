"""Keep user-required image bytes and their requested segment coverage in each delivery."""
import json

from . import timeline
from .errors import Rejected


def validate_request(value, plan):
    if not isinstance(value, dict):
        raise Rejected("必用要求必须包含选择理由与目标段")
    targets = value.get("targetSegments", [])
    if not isinstance(targets, list) or any(not isinstance(s, str) for s in targets):
        raise Rejected("目标段须为段号列表")
    if set(targets) - {s["id"] for s in (plan or {}).get("segments", [])}:
        raise Rejected("目标段不存在，请核对已采用的制作方案")
    reason = value.get("reason")
    fitness = value.get("fitness", "not_tested")
    limitations = value.get("limitations", "")
    if not isinstance(reason, str) or not reason.strip():
        reason = "用户指定必用"
    if fitness not in ("not_tested", "pass", "limited", "blocked") or not isinstance(limitations, str):
        raise Rejected("用途适配或限制说明无效")
    if fitness in ("limited", "blocked") and not limitations.strip():
        raise Rejected("请说明这张必用图受限的用途或缺陷范围")
    return dict(targetSegments=list(dict.fromkeys(targets)), selectedBy="user", reason=reason.strip(),
                fitness=fitness, limitations=limitations.strip())


def raw_requirements(db, eid, *, include_inactive=False):
    result = []
    for row in db.execute(
        "SELECT c.asset_version_id,c.shot_ids,a.name,v.sha256,i.details FROM image_choice c "
        "JOIN asset_version v ON v.id=c.asset_version_id JOIN asset a ON a.id=v.asset_id "
        "JOIN episode e ON e.id=c.episode_id AND e.id=a.episode_id AND e.project_id=a.project_id "
        "LEFT JOIN required_image_details i ON i.choice_id=c.id "
        "WHERE c.episode_id=? AND c.mark='required' ORDER BY c.created_at,c.id", (eid,)):
        details = json.loads(row["details"]) if row["details"] else dict(
            targetSegments=[], selectedBy="unrecorded", reason="", fitness="not_tested", limitations="")
        details.setdefault("sha256", row["sha256"])
        if details.get('inactive') and not include_inactive:continue
        result.append(dict(versionId=row["asset_version_id"], name=row["name"], shotIds=json.loads(row["shot_ids"]),
                           **details))
    return result


def requirements(db,eid,plan=None):
    from . import referenceops
    rules=referenceops.requirements(db,eid,plan or referenceops.current_plan(db,eid),raw_requirements(db,eid))
    return grouped_rules(rules,plan)


def grouped_rules(rules,plan):
    lookup={p["segment"]:g for g,parts in (plan or {}).get("generationMap",{}).items() for p in parts}
    if not lookup:return rules
    return [dict(r,bindingBase=r.get("bindingBase",dict(targetSegments=r["targetSegments"])),
                 targetSegments=list(dict.fromkeys(lookup.get(s,s) for s in r["targetSegments"]))) for r in rules]


def drifted_shots(rule, by_shot, selected):
    basis = rule.get('shotBasis')
    if not isinstance(basis, dict):
        return []
    return sorted(sid for sid in rule['shotIds'] if sid in basis and sid in by_shot
                  and by_shot[sid]['segment'] in selected
                  and timeline.shot_fingerprint(by_shot[sid]) != basis[sid])


def strategy_finding(rule,sid):
    return dict(kind='binding_strategy',versionId=rule['versionId'],affectedSegments=[sid],file=rule['name'],
                problem=f"{sid} 的必用图与本段参考策略不匹配，请核对目标段或制作方案")


def check_scope(rules, plan, scope, selected, used, *, review_shot_changes=False):
    selected = set(selected)
    by_shot = {s["id"]: s for s in plan["shots"]}
    shots = {sid: s["segment"] for sid, s in by_shot.items()}
    segments = {s["id"] for s in plan["segments"]}
    included, problems = [], []
    for rule in rules:
        targets = set(rule["targetSegments"])
        targets.update(shots[s] for s in rule["shotIds"] if s in shots)
        hits = used.get(rule["sha256"], set()) & selected
        expected = targets & selected
        if scope == "trial" and not expected and not hits:
            continue
        if scope == "full" and (targets - segments or set(rule["shotIds"]) - shots.keys()):
            problems.append(dict(stage="assets", kind="binding_target_missing", versionId=rule['versionId'],
                                 affectedSegments=sorted(expected), missingSegments=sorted(targets-segments),
                                 shotIds=sorted(set(rule["shotIds"])-shots.keys()), segment=None,
                                 file=rule["name"], problem="必用图的目标段或镜号已不在已采用方案中"))
        drifted = drifted_shots(rule, by_shot, selected) if review_shot_changes else []
        if drifted:
            segs = sorted({by_shot[s]["segment"] for s in drifted})
            problems.append(dict(stage="assets", kind="binding_drift", affectedSegments=segs,
                                 versionId=rule["versionId"], segment="、".join(segs), file=rule["name"],
                                 shotIds=drifted, problem="必用图绑定的镜头内容已变化，须核对绑定是否仍指原动作：" + "、".join(drifted)))
        missing = sorted(expected - hits)
        if missing or not hits:
            problems.append(dict(stage="assets", kind="required_reference", affectedSegments=missing, versionId=rule["versionId"], segment="、".join(missing) or None, file=rule["name"],
                                 problem="必用图未落实到要求的正式输入段：" + ("、".join(missing) or "至少一段")))
        included.append(dict(rule, requiredHere=sorted(expected), usedHere=sorted(hits)))
    return included, problems


def verify_manifest(manifest, files):
    rules = manifest["workbench"].get("requiredImages", [])
    if manifest["workbench"].get("page", {}).get("requiredImages", []) != rules:
        raise ValueError("交付页与清单登记的必用图不同")
    assets = {a["id"]:a for a in manifest["assets"] if a["type"] == "image"}
    if rules and any(a["sha256"] != files.get(a["path"]) for a in assets.values()):
        raise ValueError("必用图核对所用的素材指纹与交付原件不符")
    for rule in rules:
        hits = sorted(s["id"] for s in manifest["segments"] if any(
            assets.get(ref["asset_id"], {}).get("sha256") == rule["sha256"] for ref in s["references"]))
        if not hits or hits != rule["usedHere"] or set(rule["requiredHere"]) - set(hits):
            raise ValueError("必用图未落实到本次交付的实际输入：" + rule["name"])
