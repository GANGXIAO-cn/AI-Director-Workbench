"""Deterministic draft for the user-facing '从方案起草提示词' action."""
import json
import re
from . import timeline, readable, acting, imagechoices, shotrefs, referenceops
from .db import connect
from .errors import PromptBindingRequired, Rejected
from .workflow import binding_candidate
from .delivery import fmt

def draft(wb, eid, *, bindings_only=False, segments=None):
    with connect(wb.db_path) as db:
        ep = wb._kickoff(db, eid)
        plan = wb._adopted_content(db,eid,"plan")
        from .promptbindings import prompt_plan, scoped_missing_targets
        plan=prompt_plan(db,eid,plan)
        if not plan: raise Rejected("请先采用本集制作方案")
        working = binding_candidate.get()
        review_shot_changes = bool(working and working['episode'] == eid)
        plan_id = (working['version'] if working and working['episode']==eid else
                   db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='plan'", (eid,)).fetchone()[0])
        files = {r["role"]:r["text"] for r in wb._source_entries(db,eid,"prompts")}
        choices = [dict(r) for r in db.execute("SELECT * FROM image_choice WHERE episode_id=? AND mark IN ('required','adopted') ORDER BY created_at,id",(eid,))]
        rules=imagechoices.requirements(db,eid,plan)
        if segments is not None and not review_shot_changes:
            scoped_missing_targets(db, plan_id, rules, plan, segments)
        effective={r['versionId']:r for r in rules}
        choices=[c for c in choices if c['mark']!='required']+[
            dict(asset_version_id=r['versionId'],shot_ids=json.dumps(r['shotIds']),mark='required') for r in rules]
        operations,_=referenceops.decisions(db,eid,plan)
        cells = {(r[0],r[1]):r[2] for r in db.execute(
            "SELECT asset_version_id,shot_id,cell FROM grid_cell_binding WHERE plan_version_id=? ORDER BY cell", (plan_id,))}
    blocks=json.loads(files.get("promptStandard","{}")).get("blocks",{})
    standards=json.loads(files.get("characterStandard","{}"))
    from . import roleassembly, outputtemplates
    paired = roleassembly.paired(standards)
    profile = plan.get("videoProfile") or {}
    layout = profile.get("outputTemplate")
    # Projects with only legacy, free-form manuscripts can still opt into an
    # edited layout or a project-level English style without redoing their cast.
    use_layout = layout and (layout != outputtemplates.default(profile["format"])
                             or blocks.get("visual_style", {}).get("en"))
    roles=standards.get("roles",{})
    from .videogroups import matrix as group_cast
    original_cast = wb.cast_matrix(eid)
    original_cells = {r["segment"]:r["cells"] for r in original_cast["rows"]}
    matrix = group_cast(plan,original_cast)
    cast={r["segment"]:r["cells"] for r in matrix["rows"]}
    assets={a["id"]:a for a in wb.episode_assets(eid) if a["kind"]=="image"}
    lay=timeline.layout(plan)
    requirements = rules if plan.get("generationMap") else [a["requirement"] for a in assets.values() if "requirement" in a]
    used = {}
    limits_by_hash = {}
    for rule in requirements:
        if rule["limitations"]:
            limits_by_hash.setdefault(rule["sha256"], []).append(rule["limitations"])
    byid={s["id"]:s for s in plan["shots"]}
    readings = acting.report(plan)
    if readings["errors"]:
        raise Rejected("；".join(readings["errors"]))
    spoken, voices = {}, {}
    for line in readings["rows"]:
        spoken.setdefault(line["shot"], []).append(line)
        for later in line["continuingShots"]:
            if byid[later].get("continuation") != "same":
                voices.setdefault(later, []).append(line["speaker"])
    board_scope = {}
    if shotrefs.plan_enabled(plan):
        for row,shot in zip(shotrefs.board_rows(plan), (w for seg in lay["segments"] for w in seg["shots"]), strict=True):
            for role in re.split(r"[、,，\s]+", row[shotrefs.ROLES]):
                board_scope.setdefault((row["段ID"],role.casefold()), []).append(shot)
    out={}
    for seg in lay["segments"]:
        sid=seg["id"]
        if segments is not None and sid not in segments:continue
        grid=seg["strategy"]=="grid"
        refs={}; identities=[]; lines=[]; role_ids=set(); bound_text={}
        def add(vid, use, shot_ids=(), usage=None, subjects=()):
            if assets.get(vid, {}).get('supersededProductReference'):
                raise Rejected(f"{sid} 仍引用已被上传原图替换的旧商品图，请只纠正本段引用")
            shot_ids=referenceops.permitted(operations,vid,list(shot_ids) or seg['shots'])
            if not shot_ids:return
            if vid not in assets: raise Rejected(f"{sid} 的{use}不是本集可用图片")
            if plan.get("generationMap"):
                vid=next((old for old in refs if assets[old]["sha256"]==assets[vid]["sha256"]),vid)
            if vid in refs:
                if use not in refs[vid]["role"].split("、"): refs[vid]["role"] += "、"+use
            else:
                refs[vid]=dict(assetVersionId=vid,label=f"图片{len(refs)+1}",kind="image",role=use,grid=bool(assets[vid]["grid"]))
            if usage:
                uses=refs[vid].setdefault('usage',[])
                if usage not in uses:uses.append(usage)
            if subjects:
                ids=refs[vid].setdefault('subjectIds',[])
                ids.extend(k for k in subjects if k not in ids)
            if shot_ids:
                target = refs[vid].setdefault("shots", [])
                target.extend(s for s in shot_ids if s not in target)
        segment=next(s for s in plan['segments'] if s['id']==sid)
        for ref in segment.get('referenceImages',[]):
            if isinstance(ref,dict) and ref.get('imageId'):
                add(ref['imageId'],ref.get('purpose') or '分镜指定参考',ref.get("sourceShots",seg["shots"]))
        for s in seg["shots"]:
            shot=byid[s]; t=lay["shots"][s]
            if not grid:
                for fld,use in [("startAssetId","起幅"),("endAssetId","落幅")]:
                    if shot.get(fld): add(shot[fld],s+use,[s],"start_frame" if fld=="startAssetId" else "end_frame")
            if bindings_only: continue
            marker = "起镜" if not lines else ("同镜延续" if shot.get("continuation") == "same" else "切镜")
            action = "，".join(readable.strip_matching_window_prefix(str(shot[k]),t["seg_start_ms"],t["seg_end_ms"]).strip().rstrip("。，") for k in ("camera","action","performance","gaze","reaction","sound") if shot.get(k))
            for speaker in voices.get(s, []):
                action += f"。<scenetrans> 沿用上一镜{speaker}的声音，继续说完原句"
            for cue in spoken.get(s, []):
                direction = f"（{cue['direction']}）" if cue["direction"] else ""
                across = "，声音越过切点连续 <scenetrans>" if any(byid[k].get("continuation") != "same" for k in cue["continuingShots"]) else ""
                action += (f"。段内 {cue['start_ms']/1000:g} 秒起，{cue['speaker']}{direction}说「{cue['text']}」"
                           f"，用 {cue['speech_ms']/1000:g} 秒说完，句后停 {cue['pause_ms']/1000:g} 秒{across}")
            window = readable.compact_window_headers(f"{fmt(t['seg_start_ms'])}-{fmt(t['seg_end_ms'])}")
            lines.append(f"{window}\n{marker}，{action}。")
        fixed_labels, fixed_scopes = {}, {}
        for role,binding in cast.get(sid,{}).items():
            if binding["status"]!="ok": continue
            if paired and shotrefs.plan_enabled(plan) and not board_scope.get((sid,role.casefold())):
                continue
            if not grid and binding.get("assetVersionId"):
                parts=plan.get("generationMap",{}).get(sid,[])
                if len(parts)>1:
                    for part in parts:
                        cell=original_cells.get(part["segment"],{}).get(role,{})
                        if cell.get("status")=="ok" and cell.get("assetVersionId"):
                            scope=[w["shot"] for w in part["shots"] if w["shot"] in board_scope.get((sid,role.casefold()),seg["shots"])]
                            if scope:add(cell["assetVersionId"],role+"身份",scope,"identity",[role])
                else:
                    add(binding["assetVersionId"],role+"身份",board_scope.get((sid,role.casefold()), ()),"identity",[role])
            baseline = matrix["roster"].get(role, {})
            description = baseline.get("appearance")
            standard_id = original_cast.get("fixedStandards", {}).get(role.casefold(), {}).get("id")
            std=roles.get(standard_id) or next((v for k,v in roles.items() if role.casefold() in
                      {s.casefold() for s in (k, v.get("name"), *(v.get("aliases") or [])) if s}),None)
            if paired and std and not grid and not any(assets[v]["sha256"] == std.get("sha256") for v in refs):
                identity = next((aid for aid,a in assets.items() if a["sha256"] == std.get("sha256")), None)
                if identity:
                    add(identity,role+"固定身份原图",board_scope.get((sid,role.casefold()), ()),"identity",[role])
            if description:
                if not std or description not in std.get("video_zh", ""):
                    identities.append(role+"："+description)
                if grid and binding.get("assetVersionId") and assets[binding["assetVersionId"]]["grid"]:
                    add(binding["assetVersionId"],"本段九宫格",seg["shots"])
                elif not grid and std and baseline.get("assetVersionId"):
                    add(baseline["assetVersionId"],role+"固定身份原图",board_scope.get((sid,role.casefold()), ()),"identity",[role])
            if std and std.get("video_zh"):
                if grid:
                    identities.append(std["video_zh"])
                else:
                    vid = next((v for v in refs if assets[v]["sha256"] == std.get("sha256")), None)
                    if not vid:
                        raise Rejected(f"{sid} 缺少 {role} 的固定身份原图，请在角色页登记并绑定")
                    bound_text[vid] = std["video_zh"]
                key = next(k for k,v in roles.items() if v is std)
                role_ids.add(key)
                fixed_scopes[key] = board_scope.get((sid,role.casefold()),seg["shots"] if len(seg["shots"])==1 else [])
                if not grid:
                    fixed_labels[key] = refs[vid]["label"]
        for c in choices:
            vid=c["asset_version_id"]; shots=set(json.loads(c["shot_ids"]))
            requirement = effective.get(vid,{}) if c["mark"]=="required" else {}
            wanted = sid in requirement.get("targetSegments", [])
            if requirement and not requirement["targetSegments"] and not shots and len(lay["segments"]) == 1:
                wanted = True
            if wanted and bool(assets[vid]["grid"]) != grid:
                issue = imagechoices.strategy_finding(requirement,sid)
                raise PromptBindingRequired(issue['problem'],plan_id,[issue])
            if vid in assets and bool(assets[vid]["grid"])==grid and (wanted or shots.intersection(seg["shots"])):
                if wanted:
                    vid = next((bound for bound in refs if assets[bound]["sha256"] == assets[vid]["sha256"]), vid)
                targets=requirement.get("bindingBase",{}).get("targetSegments",[]) if plan.get("generationMap") else []
                ids=[s for s in seg["shots"] if s in shots or (wanted and not shots and (not targets or byid[s].get("sourceSegment") in targets))]
                if ids:add(vid,"本段九宫格" if grid else "镜头参考",ids)
        if not refs:
            candidates=[a for a in assets.values() if not a.get('supersededProductReference') and bool(a["grid"])==grid and a["category"] != "product_reference"
                        and a["origin"] != "kickoff_reference" and referenceops.permitted(operations,a['id'],seg['shots'])]
            if shotrefs.plan_enabled(plan):
                identity_ids = {info["assetVersionId"] for info in matrix["roster"].values() if info.get("assetVersionId")}
                present_ids = {binding.get("assetVersionId") for binding in cast.get(sid,{}).values() if binding["status"]=="ok"}
                candidates = [a for a in candidates if a["id"] not in identity_ids or a["id"] in present_ids]
            if grid: candidates=[a for a in candidates if a["name"].split(" ")[0]==sid or a["name"].startswith(sid+"-")]
            if len(candidates)!=1:
                message=f"{sid} 请先为本段镜头明确选图：在镜卡绑定起落幅，或为本段标记必用图。"
                # An orphaned required image can itself be the reason no reference was selected.
                _,issues=imagechoices.check_scope(requirements,plan,"trial" if segments is not None else "full",segments if segments is not None else {s["id"] for s in lay["segments"]},{}, review_shot_changes=review_shot_changes)
                unplaced={r['versionId'] for r in requirements if not r['targetSegments'] and not r['shotIds']}
                findings=[p for p in issues if p['kind']=='binding_target_missing'
                          or p['kind']=='binding_drift' and sid in p['affectedSegments']
                          or p['kind']=='required_reference' and p['versionId'] in unplaced]
                if findings:raise PromptBindingRequired(message,plan_id,findings)
                raise Rejected(message)
            add(candidates[0]["id"],"本段九宫格" if grid else "场面参考",seg["shots"] if grid else ())
        if grid and len(refs)!=1: raise Rejected(f"{sid} 有多张九宫格匹配，请明确本段采用版本")
        def fixed(key):
            return blocks.get(key,{}).get("zh","")
        def join(*values):
            return "\n".join(v for v in values if v)
        if {"milo","leo"} <= role_ids and (not paired or set(fixed_scopes["milo"]) & set(fixed_scopes["leo"])):
            pair = standards.get("pair_rules",{}).get("milo+leo",{}).get("video_zh")
            if pair:
                identities.append(pair)
        definitions = []
        for vid, ref in refs.items():
            definition = ref["label"] + "：" + bound_text.get(vid, ref["role"] + "。")
            digest = assets[vid]["sha256"]
            used.setdefault(digest, set()).add(sid)
            ref['limitations']=list(dict.fromkeys(limits_by_hash.get(digest,[])))
            definitions.append(join(definition, *[limit for limit in ref['limitations'] if limit not in definition]))
        from .materialcontext import binding_context
        inherited_uses=[binding_context(ref) for ref in refs.values()]
        sound=dict(bgm=False,silent=False,ambience=[],dialogue=[cue['text'] for shot in seg['shots'] for cue in spoken.get(shot,[])])
        if bindings_only:
            from .fixedvideo import rules
            if grid:
                fixed_labels = {k: next(iter(refs.values()))["label"] for k in sorted(role_ids)}
            try:
                fixed_roles = rules(standards, fixed_labels, grid=grid, scopes=fixed_scopes)
            except ValueError as exc:
                raise Rejected(f"{sid} {exc}") from exc
            out[sid]=dict(refs=list(refs.values()),materialUses=inherited_uses,sound=sound)
            if paired or use_layout:
                if not paired:
                    fixed_roles = [dict(r, shots=fixed_scopes.get(r["role"]) or seg["shots"])
                                   for r in fixed_roles]
                for vid,ref in refs.items():
                    ref["sha256"]=assets[vid]["sha256"]
                windows = [dict(byid[s]) for s in seg["shots"]]
                if grid:
                    for w in windows:
                        w["gridCell"] = cells.get((next(iter(refs)),w["id"]))
                out[sid]["assembly"]=outputtemplates.bind(
                    roleassembly.scaffold(fixed_roles,list(refs.values()),windows),profile,blocks)
            if fixed_roles:
                out[sid]["fixedRoles"] = fixed_roles
            continue
        definitions = join(*definitions, fixed("reference_use"))
        visual = join(fixed("visual_style"), fixed("motion"), ep["spec"].get("style"))
        opening = byid[seg["shots"][0]].get("opening") or byid[seg["shots"][0]]["action"]
        audio = join(ep["spec"].get("sound"), fixed("cats_silent") if role_ids & {"milo","leo"} else "", "non_diegetic_music: N/A")
        if grid:
            parts = dict(zip(readable.GRID, [join(definitions, fixed("grid_reference")),join(*identities) or "按本段九宫格中的角色。",
                         visual or "沿用本段九宫格的空间。",opening,join(*lines),"保持本段已列机位与真实剪点。",
                         audio,fixed("frame_text") or "按本段方案。"]))
        else:
            parts = dict(zip(readable.FLEX, [join(definitions,*identities),visual or "按采用的场景、角色与镜头方案。",
                         opening,join(*lines),join(audio,fixed("frame_text"))]))
        fixed_sections={title:[] for title in parts}
        def freeze(title,*values):fixed_sections[title].extend(v for v in values if v)
        freeze('【分镜参考】' if grid else '【参考素材】',fixed('reference_use'),fixed('grid_reference') if grid else '')
        freeze('【主角】' if grid else '【参考素材】',*identities)
        if not grid:
            freeze('【参考素材】',*(refs[v]['label']+'：'+text for v,text in bound_text.items()))
        freeze('【环境】' if grid else '【基本设定】',fixed('visual_style'),fixed('motion'))
        freeze('声音与音乐：' if grid else '【声音与文字】',fixed('cats_silent') if role_ids & {'milo','leo'} else '')
        freeze('画面文字：' if grid else '【声音与文字】',fixed('frame_text'))
        # Validate the program-owned timeline before sending it as a model example.
        readable.flat_windows(join(*lines),seg['duration_ms'],sid)
        out[sid]=dict(materialUses=inherited_uses, refs=list(refs.values()), txt=readable.render(parts), prompt_format="readable_v3", fixedSections=fixed_sections,
                      blocks=parts, sound=sound)
    _, missing = imagechoices.check_scope(requirements, plan, "trial" if segments is not None else "full", out, used, review_shot_changes=review_shot_changes)
    if missing:
        raise PromptBindingRequired("请在素材页确认必用图的目标段：" + "、".join(dict.fromkeys(p["file"] for p in missing)), plan_id, missing)
    return dict(segments=out)
