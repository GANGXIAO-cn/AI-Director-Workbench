"""Project storyboard review/ruling evidence onto adopted scenes (分场) and local writes onto segments."""
import json
import re

from . import boardnotes, planscenes, revisionreview
from .planreview import _compact_shot_edge


def bound_references(rows, shot_ids):
    result = []
    for row in rows:
        shots = [s for s in row["reference"].get("shots", []) if s in shot_ids]
        if shots:
            binding = dict(row.get("binding") or {}, shots=shots)
            assessment = row.get("assessment") or {}
            result.append(
                dict(
                    assetVersionId=row["assetVersionId"],
                    binding=binding,
                    reference=dict(row["reference"], shots=shots),
                    critical=assessment.get("critical"),
                    minor=assessment.get("minor"),
                    productSource=row.get("productSource"),
                    adoptedUses=row.get("adoptedUses", []),
                )
            )
    return result


def handoffs(plan, sid):
    order = [s["id"] for s in sorted(plan["segments"], key=lambda s: s.get("order", 0))]
    if sid not in order:
        return {}
    index = order.index(sid)
    shots = sorted(plan["shots"], key=lambda s: s.get("order", 0))
    result = {}
    if index:
        previous = next((s for s in reversed(shots) if s["segment"] == order[index - 1]), None)
        result["previous"] = _compact_shot_edge(previous)
    if index + 1 < len(order):
        following = next((s for s in shots if s["segment"] == order[index + 1]), None)
        result["next"] = _compact_shot_edge(following)
    return result


def local_slice(data, sid, plan):
    shots = [s for s in data["shots"] if s["segment"] == sid]
    shot_ids = {s["id"] for s in shots}
    script = [s for s in data["shootingSegments"] if s["id"] == sid]
    scenes = {s.get("sceneId") for s in script} | {(s.get("origin") or {}).get("scene") for s in shots}
    observations = bound_references(data["observations"], shot_ids)
    image_ids = [r["assetVersionId"] for r in observations]
    return dict(
        shots=shots,
        segments=[s for s in data["segments"] if s["id"] == sid],
        scriptScenes=[s for s in data["scriptScenes"] if s["id"] in scenes],
        shootingSegments=script,
        notes=data["notes"],
        decisions=[d for d in data["decisions"] if not d.get("scenes") or scenes.intersection(d["scenes"])],
        settings=data["settings"],
        handoffs=handoffs(plan, sid),
        stageRequirements=data["stageRequirements"],
        observations=observations,
        imageIds=image_ids,
    )


def scene_slice(data, scene_id, seg_ids, all_scene_ids):
    seg_id_set = set(seg_ids)
    shots = []
    for s in data["shots"]:
        if s["segment"] not in seg_id_set:
            continue
        origin = s.get("origin") if isinstance(s.get("origin"), dict) else {}
        if origin.get("scene") != scene_id:
            s = dict(s, origin=dict(origin, scene=scene_id))
        shots.append(s)
    shot_ids = {s["id"] for s in shots}
    observations = planscenes.dedupe_scene_references(
        bound_references(data.get("observations", []), shot_ids), shot_ids
    )
    image_ids = [r["assetVersionId"] for r in observations]
    packet = dict(
        reviewScene=scene_id,
        shots=shots,
        segments=[dict(s, sceneId=scene_id) for s in data["segments"] if s["id"] in seg_id_set],
        scriptScenes=[s for s in data.get("scriptScenes", []) if s["id"] == scene_id],
        shootingSegments=[s for s in data.get("shootingSegments", []) if s["id"] in seg_id_set],
        notes=planscenes.filter_scene_notes(data["notes"], scene_id, all_scene_ids),
        decisions=[d for d in data.get("decisions", []) if not d.get("scenes") or scene_id in d["scenes"]],
        settings=data.get("settings"),
        stageRequirements=data.get("stageRequirements"),
        observations=observations,
        imageIds=image_ids,
    )
    planscenes.assert_single_scene_scope(scene_id, packet, all_scene_ids)
    return packet


def evidence(wb, cid, key, scope_label, packet, instruction):
    """Use the existing durable expert receipt, including on the next resume."""
    from . import productionnotes

    result, _ = wb._continuous_bounded_json(
        cid,
        "分镜分场核对",
        key + ":" + scope_label,
        instruction + ' 只看当前分场内的全部拍摄段与镜头，严禁跨分场对照。reply 提交 {"finding":"简述已落实的可见动作，或具体硬伤、原句、镜号和最少改法"}。'
        "保留关键镜号和实际引用代号。审美优化作为备注，未展开的其他场不列为缺失。",
        productionnotes.model_value(packet),
        lambda a: []
        if isinstance(a, dict) and isinstance(a.get("finding"), str) and a["finding"].strip()
        else ["须写出本场核对结果"],
        stage="plan",
    )
    row = dict(scene=scope_label, finding=result["finding"])
    if isinstance(result.get("evidence"), list):
        row["evidence"] = result["evidence"]
    return row


def _slim_scene_note_packet(data, scene_id, seg_ids, all_scene_ids, problem):
    packet = scene_slice(data, scene_id, seg_ids, all_scene_ids)
    # The image review and approval already happened in 07. For a reminder
    # carry the binding's actual use and restrictions, not each asset's audit history.
    packet["observations"] = [
        dict(
            assetVersionId=r["assetVersionId"],
            role=r["binding"].get("role"),
            usage=r["binding"].get("usage"),
            limitations=r["binding"].get("limitations"),
            shots=r["reference"]["shots"],
        )
        for r in packet["observations"]
    ]
    if isinstance(packet.get("settings"), list):
        packet["settings"] = [
            dict(content=r["content"], strength=r.get("strength"))
            if isinstance(r, dict) and "content" in r
            else r
            for r in packet["settings"]
        ]
    allowed_locs = set(seg_ids) | {s["id"] for s in packet["shots"]} | {scene_id}
    raw_locations = data.get("locations") or {}
    if isinstance(raw_locations, dict):
        scoped_locations = {k: v for k, v in raw_locations.items() if k in allowed_locs}
    else:
        scoped_locations = [i for i in raw_locations if i in allowed_locs]
    packet.update(
        problem=problem,
        responses=boardnotes.project(data.get("responses", []), allowed_locs),
        assignments=[r for r in data.get("assignments", []) if r.get("owner") in ("acting","plan")
                     and (not r.get("sceneIds") or scene_id in r["sceneIds"])],
        locations=scoped_locations,
        upstreamStages=data.get("upstreamStages", []),
        evidenceCatalog=data.get("evidenceCatalog", []),
        inspectedSources=data.get("inspectedSources", {}),
        recordContract=data.get("recordContract", {}),
        previousFailures=data.get("previousFailures", []),
    )
    planscenes.assert_single_scene_scope(scene_id, packet, all_scene_ids)
    return packet, allowed_locs


def run_scene_note_ruling(
    wb,
    cid,
    vid,
    key,
    data,
    problem,
    plan,
    instruction,
    validate,
    basis_token,
    *,
    allowed,
    sources,
    seen,
    inspected_sources,
    references_checked,
    basis_notes,
):
    """Decide a 08 production reminder strictly per scene and merge decisions in code without any cross-scene model call."""
    from . import noteprotocol, productionnotes as pn

    script = dict(
        scenes=data.get("scriptScenes") or [],
        shootingSegments=data.get("shootingSegments") or [],
    )
    resolved = planscenes.resolve_plan_scenes(plan, script)
    present_seg_ids = {s["id"] for s in data["segments"]}
    scene_groups = [
        (u["sceneId"], [sid for sid in u["segmentIds"] if sid in present_seg_ids])
        for u in resolved["scenes"]
    ]
    scene_groups = [(sc, sids) for sc, sids in scene_groups if sids]

    if data.get("responses"):
        from .db import connect
        with connect(wb.db_path) as db:
            data = dict(data, responses=boardnotes.with_saved_parts(db, vid, data["responses"]))
    if len(scene_groups) <= 1:
        if len(scene_groups) == 1:
            sc, sids = scene_groups[0]
            packet, _ = _slim_scene_note_packet(data, sc, sids, resolved["sceneOrder"], problem)
            merged_data = {**data, **packet}
        else:
            merged_data = dict(data, problem=problem)
        ans, basis = wb._continuous_bounded_json(
            cid,
            "单条制作提醒核对",
            f"{vid}:{key}:{basis_token}",
            instruction,
            pn.model_value(merged_data),
            validate,
            stage="plan",
        )
        return ans, basis, merged_data

    # Multiple scenes: each scene independently decides its own disposition
    # (record / body / reference / inspect). Combine deterministically in code.
    per_scene = []
    bases = []
    for scene_id, seg_ids in scene_groups:
        packet, scene_locs = _slim_scene_note_packet(data, scene_id, seg_ids, resolved["sceneOrder"], problem)

        def validate_scene(ans, _sc=scene_id, _scene_locs=scene_locs):
            if not isinstance(ans, dict) or not isinstance(ans.get("reason"), str) or not ans["reason"].strip():
                return ["给出本场判断与实际依据"]
            obsolete = ans.get("obsoleteWhereIds", [])
            if not isinstance(obsolete, list) or any(not isinstance(i, str) or i not in _scene_locs for i in obsolete):
                return ["obsoleteWhereIds 只用于明确指出已失效的旧落点"]
            mode = ans.get("mode")
            if mode == "upstream":
                mode = "body"
            ids = ans.get("whereIds")
            if (
                mode not in ("record", "body", "reference", "inspect")
                or not isinstance(ids, list)
                or any(not isinstance(i, str) or i not in allowed or i not in _scene_locs for i in ids)
            ):
                return ["选择本场的处理方式并列出有效落点"]
            if mode == "reference" and references_checked:
                return ["点名引用已经核对。如正文已落实请给出登记参数，否则点名正文改法"]
            if mode in ("body", "reference"):
                if not ids or not set(ids) <= _scene_locs:
                    return [f"本场（{_sc}）的 {mode} 修改只允许点名本场落点"]
            requests = ans.get("sourceKeys", [])
            if not isinstance(requests, list) or any(not isinstance(k, str) or k not in sources for k in requests):
                return ["sourceKeys 只能选择 evidenceCatalog 中真实存在的资料键"]
            if mode == "inspect" and not (set(ids) - seen or set(requests) - set(inspected_sources)):
                return ["这些位置和资料已提供或已确认缺失，请据本场依据作可执行决定"]
            if mode == "record" and ans.get("response") is not None:
                resp = ans["response"]
                if not isinstance(resp, dict):
                    return ["response 须为登记对象"]
                # Allow a scene with no direct match to report empty whereIds or valid response
                if resp.get("whereIds") or resp.get("status") == "reassign":
                    errors = noteprotocol.response_errors("plan", key, resp, plan, basis_notes)
                    if errors:
                        return errors
                    if not set(resp["whereIds"]).issubset(set(ids)):
                        return ["whereIds 须包含登记 response 的全部落点"]
            return []

        sc_instruction = (
            f"本次仅核对分场 {scene_id} 对制作提醒 {key} 的落实情况，严禁跨分场对照或推测其他场。"
            "只对本场能核实的动作、时序和图片用途作出独立决定（record / body / reference / inspect）。"
            + instruction
        )
        ans, b = wb._continuous_bounded_json(
            cid,
            "单条制作提醒核对",
            f"{vid}:{key}:scene:{scene_id}:{basis_token}",
            sc_instruction,
            pn.model_value(packet),
            validate_scene,
            stage="plan",
        )
        if ans.get("mode") == "upstream":
            evidence_pkt = dict(
                reviewScene=scene_id,
                problem=ans["reason"],
                note=key,
                locations=ans.get("whereIds", []),
                current=[r for k in ("segments", "shots") for r in packet.get(k, []) if r["id"] in ans.get("whereIds", [])],
            )
            order, b = wb._continuous_bounded_json(
                cid,
                "本阶段动作处理",
                f"{vid}:{key}:scene:{scene_id}",
                f"上游稿作为标准。仅在分场 {scene_id} 内提出可执行的拍摄处理，严禁跨场。只提交 {{stage, instruction}}。",
                evidence_pkt,
                lambda a: []
                if isinstance(a, dict) and a.get("stage") == "plan" and isinstance(a.get("instruction"), str)
                and a["instruction"].strip() and a["instruction"] != ans["reason"]
                else ["须给出本场具体改法"],
                stage="plan",
            )
            ans = dict(ans, mode="body", reason=order["instruction"])
        per_scene.append((scene_id, ans))
        bases.append(f"{scene_id}:{b}")

    merged_basis = "|".join(bases)
    all_obsolete = list(dict.fromkeys(
        loc for _, a in per_scene for loc in (a.get("obsoleteWhereIds") or [])
    ))

    inspect_items = [(sc, a) for sc, a in per_scene if a.get("mode") == "inspect"]
    if inspect_items:
        merged_ids = list(dict.fromkeys(loc for _, a in inspect_items for loc in (a.get("whereIds") or [])))
        merged_sources = list(dict.fromkeys(k for _, a in inspect_items for k in (a.get("sourceKeys") or [])))
        merged_reason = "；".join(f"{sc}：{a['reason']}" for sc, a in inspect_items)
        combined = dict(mode="inspect", whereIds=merged_ids, sourceKeys=merged_sources, reason=merged_reason, stage="plan")
        if all_obsolete:
            combined["obsoleteWhereIds"] = all_obsolete
        return combined, merged_basis, data

    body_items = [(sc, a) for sc, a in per_scene if a.get("mode") == "body"]
    if body_items:
        merged_ids = list(dict.fromkeys(loc for _, a in body_items for loc in (a.get("whereIds") or [])))
        merged_reason = "；".join(f"{sc}：{a['reason']}" for sc, a in body_items)
        combined = dict(mode="body", whereIds=merged_ids, reason=merged_reason, stage="plan")
        if all_obsolete:
            combined["obsoleteWhereIds"] = all_obsolete
        return combined, merged_basis, data

    ref_items = [(sc, a) for sc, a in per_scene if a.get("mode") == "reference"]
    if ref_items:
        merged_ids = list(dict.fromkeys(loc for _, a in ref_items for loc in (a.get("whereIds") or [])))
        merged_reason = "；".join(f"{sc}：{a['reason']}" for sc, a in ref_items)
        combined = dict(mode="reference", whereIds=merged_ids, reason=merged_reason, stage="plan")
        if all_obsolete:
            combined["obsoleteWhereIds"] = all_obsolete
        return combined, merged_basis, data

    # All scenes decided 'record': deterministically merge applied whereIds, evidence, and response.
    merged_ids = list(dict.fromkeys(loc for _, a in per_scene for loc in (a.get("whereIds") or [])))
    merged_evidence = [
        ev for _, a in per_scene
        for ev in (a.get("evidence") if isinstance(a.get("evidence"), list) else [])
        if isinstance(ev, dict)
    ]
    merged_reason = "；".join(f"{sc}：{a['reason']}" for sc, a in per_scene)
    responses = [a["response"] for _, a in per_scene if isinstance(a.get("response"), dict)]
    applied_resps = [r for r in responses if r.get("status") == "applied" and r.get("whereIds")]
    if applied_resps:
        resp_where = list(dict.fromkeys(loc for r in applied_resps for loc in r.get("whereIds", [])))
        final_resp = dict(
            id=key,
            owner=applied_resps[0].get("owner", "plan"),
            status="applied",
            whereIds=resp_where,
            reason=merged_reason,
        )
    elif responses:
        final_resp = dict(responses[0], id=key, reason=merged_reason)
    else:
        final_resp = dict(id=key, owner="plan", status="applied", whereIds=merged_ids, reason=merged_reason)
    combined = dict(
        mode="record",
        whereIds=list(dict.fromkeys([*merged_ids, *(final_resp.get("whereIds") or [])])),
        reason=merged_reason,
        stage="plan",
        response=final_resp,
        evidence=merged_evidence,
    )
    # An expression handed on to 09 must survive even when a different
    # scene already performed its action in 08.
    if any(r.get("status") == "reassign" for r in responses):
        combined["sceneNoteEdits"] = [
            dict(field=boardnotes.FIELD, id=key, sceneIds=[scene],
                 whereIds=a.get("whereIds",[]), obsoleteWhereIds=a.get("obsoleteWhereIds",[]),
                 expectedResponse=a["response"])
            for scene,a in per_scene if isinstance(a.get("response"),dict)
            and (a["response"].get("whereIds") or a["response"].get("status")=="reassign")
        ]
    if all_obsolete:
        combined["obsoleteWhereIds"] = all_obsolete
    return combined, merged_basis, data


def note_material(wb, cid, key, data, problem, plan):
    """Legacy helper retained for compatibility; returns per-scene sliced packets without cross-scene pooling."""
    script = dict(
        scenes=data.get("scriptScenes") or [],
        shootingSegments=data.get("shootingSegments") or [],
    )
    resolved = planscenes.resolve_plan_scenes(plan, script)
    present_seg_ids = {s["id"] for s in data["segments"]}
    scene_groups = [
        (u["sceneId"], [sid for sid in u["segmentIds"] if sid in present_seg_ids])
        for u in resolved["scenes"]
    ]
    scene_groups = [(sc, sids) for sc, sids in scene_groups if sids]
    if len(scene_groups) == 1:
        sc, sids = scene_groups[0]
        packet, _ = _slim_scene_note_packet(data, sc, sids, resolved["sceneOrder"], problem)
        return {**data, **packet}
    results = []
    for scene_id, seg_ids in scene_groups:
        packet, _ = _slim_scene_note_packet(data, scene_id, seg_ids, resolved["sceneOrder"], problem)
        results.append(
            evidence(
                wb,
                cid,
                "note:" + key,
                scene_id,
                packet,
                f"只核实这一条制作提醒在本场（{scene_id}）能核实的动作、时序及有关图像用途，严禁带入或推测其他场。"
                "对已落实位置同时填写 evidence 数组，每项给 whereId 与该镜或段的逐字 quote，供系统直接登记。",
            )
        )
    return {
        **{
            k: data[k]
            for k in (
                "notes",
                "responses",
                "assignments",
                "locations",
                "upstreamStages",
                "evidenceCatalog",
                "inspectedSources",
                "recordContract",
                "previousFailures",
                "decisions",
            )
        },
        "segmentFindings": results,
    }


def _issue_location(issue):
    if not isinstance(issue, dict):
        return {}
    loc = issue.get("loc", issue.get("location"))
    if isinstance(loc, str):
        try:
            loc = json.loads(loc)
        except ValueError:
            return {}
    return loc if isinstance(loc, dict) else {}


def _issue_object_id(issue):
    value = _issue_location(issue).get("objectId")
    return value.strip() if isinstance(value, str) else ""


def _filter_scene_issues(issues, allowed_ids, notes, scene_id, locations_to_scenes):
    result = []
    for issue in issues or []:
        if _issue_object_id(issue) not in allowed_ids:
            continue
        loc = _issue_location(issue)
        keys = boardnotes.recheck_cited_reasons(loc.get("anchor"), notes, scene_id, locations_to_scenes)
        if keys:
            # The review stays intact. Its verdict on an off-scene quotation cannot
            # serve as evidence for this shot. Give the expert the still-open question.
            label = "、".join(keys)
            current = boardnotes.project([n for n in notes if n.get("id") in keys], allowed_ids)
            evidence = "\n".join(n["id"] + "：" + n["reason"] for n in current if n.get("reason"))
            scoped = dict(loc, anchor=label + " 本场落实说明", evidence=evidence or "请结合本场分镜核对落实位置。")
            field = "loc" if "loc" in issue else "location"
            issue = dict(issue, **{field: json.dumps(scoped, ensure_ascii=False) if isinstance(issue[field], str) else scoped},
                         reason="旧意见引用了其他分场的提醒说明。请对照本场登记与镜头，判断是否需要修正登记或正文。")
        result.append(issue)
    return result


def _scene_reference(row, scene_id, scene_ids):
    """Keep original image bindings. Project only their explanatory prose for this expert."""
    others = [sid for sid in scene_ids if sid != scene_id]
    def project(value):
        if isinstance(value, list):
            return [item for v in value if (item := project(v))]
        if isinstance(value, dict):
            return {k: project(v) if k not in ("shots", "subjectIds") else v for k, v in value.items()}
        if not isinstance(value, str) or not any(planscenes._mentions_scene(value, sid) for sid in others):
            return value
        # A list of examples can share a negation. Omit the mixed clause as a unit,
        # retaining the general qualification before its colon and independent sentences.
        pieces = []
        for clause in re.findall(r"[^。！？；;\n]+[。！？；;\n]*|[。！？；;\n]+", value):
            if not any(planscenes._mentions_scene(clause, sid) for sid in others):
                pieces.append(clause)
                continue
            lead = re.split(r"[:：]", clause, maxsplit=1)
            if len(lead) == 2 and lead[0].strip() and not any(planscenes._mentions_scene(lead[0], sid) for sid in others):
                pieces.append(lead[0] + "：〔分场举例略〕。")
        return "".join(pieces).strip()
    result = dict(row)
    for field in ("binding", "reference", "critical", "minor", "imageNoteConclusions"):
        if field in row:
            result[field] = project(row[field])
    if isinstance(row.get("assessment"), dict):
        assessment = dict(row["assessment"])
        use = assessment.pop("assessedUse", None)
        if isinstance(use, dict):
            scene_ids = use.get("scene_ids") or []
            if isinstance(scene_ids, str):
                scene_ids = json.loads(scene_ids)
            if not scene_ids or scene_id in scene_ids:
                assessment["assessedUse"] = dict(use, scene_ids=[scene_id] if scene_ids else [])
        result["assessment"] = project(assessment)
    if "adoptedUses" in row:
        result["adoptedUses"] = []
        for use in row["adoptedUses"]:
            scenes = use.get("scene_ids", [])
            if scenes and scene_id not in scenes:
                continue
            scoped_use = dict(use)
            if scenes:
                scoped_use["scene_ids"] = [scene_id]
            if "description" in use:
                scoped_use["description"] = project(use["description"])
            result["adoptedUses"].append(scoped_use)
    return result


def scene_expert_context(facts, material):
    """Project the same delegated instructions for both dispatch and receipt matching."""
    scene_id = material.get("reviewScene") if isinstance(material, dict) else None
    if not scene_id:
        return facts
    from . import workflow
    stages = workflow.ORDER[:workflow.ORDER.index("plan") + 1]
    scoped = []
    for item in facts["directorDecisions"]:
        if item["origin_stage"] not in stages:
            continue
        if item["scope_kind"] == "episode":
            scoped.append(item)
        elif scene_id in json.loads(item["scope_value"]):
            scoped.append(dict(item, scope_value=json.dumps([scene_id], ensure_ascii=False)))
    current = facts.get("current") or {}
    # Earlier editions may contain instructions about unrelated scenes. Their
    # full release history remains available to the version-limit check.
    released = [r for r in facts["releasedEditions"] if r["ref"] == current.get("ref") and r["stage"] == "plan"]
    return dict(facts, directorDecisions=scoped, releasedEditions=released)


def _build_scene_ruling_packet(material, plan, candidates, scene_id, seg_ids, resolved):
    all_scene_ids = resolved["sceneOrder"]
    before = material.get("before", {})
    after = material.get("after", {})
    correction = material.get("referenceCorrection") or {}
    candidate_keys = {v: k for k, v in candidates.items()}
    notes = material.get("reminderEvidence", {})
    seg_id_set = set(seg_ids)

    if before or after:
        packet = revisionreview.consult_material(
            material, dict(segments=seg_ids, sceneId=scene_id, reason=material["repairInstruction"])
        )
        packet["requested"] = [s for s in (material.get("requested") or []) if s in seg_id_set]
        shot_ids = {s["id"] for s in plan["shots"] if s["segment"] in seg_id_set}
        if material.get("shotFieldStatus"):
            packet["shotFieldStatus"] = {k:v for k,v in material["shotFieldStatus"].items() if k in shot_ids}
    else:
        # Resolve against the adopted script just as the independent reviewer
        # does, including when a historical shot has a stale origin.scene.
        scene = resolved["byScene"][scene_id]
        shots = [s for s in scene["shots"] if s["segment"] in seg_id_set]
        shot_ids = {s["id"] for s in shots}
        source = material.get("upstream") or {}
        allowed_ids = seg_id_set | shot_ids | {scene_id}
        locations_to_scenes = {**dict(zip(all_scene_ids, all_scene_ids)), **resolved["segToScene"], **resolved["shotToScene"]}
        saved = material.get("sceneReviews", {}).get(scene_id)
        review = saved or material.get("review") or {}
        issues = saved["issues"] if saved else material.get("issues", [])
        if saved or len(all_scene_ids) == 1:
            allowed_ids.update(_issue_object_id(i) for i in issues if _issue_object_id(i) not in locations_to_scenes)
        packet = dict(
            version=material.get("version"),
            stage=material.get("stage"),
            reviewScene=scene_id,
            segments=[s for s in scene["segments"] if s["id"] in seg_id_set],
            shots=shots,
            scriptSegments=[s for s in material.get("scriptSegments") or source.get("issueShootingSegments", []) if s["id"] in seg_id_set],
            scriptScenes=[s for s in material.get("scriptScenes") or source.get("issueScenes", []) if s["id"] == scene_id],
            issues=_filter_scene_issues(issues, allowed_ids, plan.get(boardnotes.FIELD, []), scene_id, locations_to_scenes),
            requirements=material.get("settings"),
        )
        if review:
            packet["review"] = dict(
                observations=[o for o in review.get("observations", [])
                              if o.get("objectId") in allowed_ids or
                              ((saved or len(all_scene_ids) == 1) and o.get("objectId") not in locations_to_scenes)],
                decision=saved["decision"] if saved else
                         "return" if any(i.get("blocking") for i in packet["issues"]) else
                         "uncertain" if packet["issues"] else "pass",
            )

    refs = planscenes.dedupe_scene_references(
        bound_references(correction.get("references", []), shot_ids), shot_ids
    )
    packet["reviewScene"] = scene_id
    packet["boundImages"] = [
        dict(key=candidate_keys[r["assetVersionId"]], **r)
        for r in refs
        if r["assetVersionId"] in candidate_keys
    ]
    packet["imageIds"] = list(
        dict.fromkeys(packet.get("imageIds", []) + [r["assetVersionId"] for r in refs])
    )
    packet["directorDecisions"] = [
        dict(d, scenes=[scene_id]) if d.get("scenes") and d.get("scope") != "episode" else d
        for d in (material.get("directorDecisions") or [])
        if isinstance(d, dict) and (d.get("scope") == "episode" or not d.get("scenes") or scene_id in d["scenes"])
    ]
    from .productionnotes import scoped_handoff
    handoff = scoped_handoff(material.get('productionHandoff') or dict(notes=material.get('productionNotes') or []),{scene_id})
    if handoff['notes']:
        packet['productionNotes']=handoff['notes']
        packet['productionAssignments']=handoff['assignments']
    scene_notes = boardnotes.project(plan.get(boardnotes.FIELD, []), seg_id_set | shot_ids | {scene_id})
    if scene_notes:
        packet[boardnotes.FIELD] = scene_notes
    if notes:
        packet["reminder"] = scene_slice(notes, scene_id, seg_ids, all_scene_ids)
    if material.get("bindingExecution"):
        be = material["bindingExecution"]
        sc_shots = [s for s in (be.get("shots") or []) if s in shot_ids]
        sc_before = {}
        for v_id, row in (be.get("before") or {}).items():
            matched = [s for s in (row.get("shots") or []) if s in shot_ids]
            if matched:
                sc_before[v_id] = dict(row, shots=matched)
        sc_after = {}
        for v_id, row in (be.get("after") or {}).items():
            matched = [s for s in (row.get("shots") or []) if s in shot_ids]
            if matched:
                sc_after[v_id] = dict(row, shots=matched)
        packet["bindingExecution"] = dict(
            be,
            shots=sc_shots or list(be.get("shots") or []),
            before=sc_before or dict(be.get("before") or {}),
            after=sc_after or dict(be.get("after") or {}),
        )
    if material.get("previousReferences"):
        prev_refs = planscenes.dedupe_scene_references(material["previousReferences"], shot_ids)
        if prev_refs:
            packet["previousReferences"] = prev_refs
            packet["imageIds"] = list(
                dict.fromkeys(packet.get("imageIds", []) + [r["assetVersionId"] for r in prev_refs])
            )
    if material.get("revisionHistory"):
        history = material["revisionHistory"]
        packet["revisionHistory"] = (dict(completedRounds=history["completedRounds"])
                                     if not before and not after and len(all_scene_ids) > 1 else history)
    if material.get("referenceDrifts"):
        packet["referenceDrifts"] = [d for d in material["referenceDrifts"] if d.get("segment") in seg_id_set]
    if material.get("localReview"):
        packet["localReview"] = [
            op for op in material["localReview"]
            if isinstance(op, dict) and (op.get("scene") == scene_id or seg_id_set.intersection(op.get("segments") or []))
        ]
    if "referenceCorrection" in material:
        keys = {r["key"] for r in packet["boundImages"]}
        packet["referenceCorrection"] = dict(
            shotIds=[sid for sid in (correction.get("shotIds") or []) if sid in shot_ids],
            directorRequired=[dict(r, shots=matched) for r in (correction.get("directorRequired") or [])
                              if (matched := [sid for sid in r["shots"] if sid in shot_ids])],
            candidates=[c for c in (correction.get("candidates") or []) if before or after or c["key"] in keys],
        )
    if notes:
        packet["reminder"]["observations"] = [_scene_reference(r, scene_id, all_scene_ids) for r in packet["reminder"]["observations"]]
    for name in ("boundImages", "references", "previousReferences"):
        if name in packet:
            packet[name] = [_scene_reference(r, scene_id, all_scene_ids) for r in packet[name]]
    planscenes.assert_single_scene_scope(scene_id, packet, all_scene_ids)
    return packet


def run_scene_ruling(wb, cid, eid, version, kind, instruction, material, candidates, validate, actions, marketing):
    """Execute 08 expert ruling strictly per scene and combine decisions in Python without any cross-scene model call."""
    from . import productfacts

    plan = version["content"]
    vid = version["id"]
    if plan.get(boardnotes.FIELD):
        from .db import connect
        with connect(wb.db_path) as db:
            plan = dict(plan, productionNoteResponses=boardnotes.with_saved_parts(db, vid, plan[boardnotes.FIELD]))

    def validate_scene(answer, segments, multiple=False, same_scene=()):
        from .planwriting import shot_scope_errors

        if isinstance(answer, dict):
            allowed = set(segments) | {s["id"] for s in plan["shots"] if s["segment"] in segments}
            for name in ("localEdit", "reminderEdit"):
                edit = answer.get(name)
                if not isinstance(edit, dict) or edit.get("field") != boardnotes.FIELD:
                    continue
                response = edit.get("expectedResponse")
                if not isinstance(response, dict):
                    continue
                related = [r for r in plan.get(boardnotes.FIELD, []) if r.get("id") == edit.get("id")
                           and allowed.intersection(boardnotes.locations(r))]
                named = set(edit.get("whereIds") or []) | set(response.get("whereIds") or [])
                hits = [r for r in related if named.intersection(boardnotes.locations(r))]
                old = hits[0] if len(hits)==1 else related[0] if len(related)==1 else {}
                errors = boardnotes.prepare_scene_edit(edit, answer.get("obsoleteWhereIds", []), old, allowed)
                if errors:
                    return errors
                from . import noteprotocol, productionnotes
                from .db import connect
                with connect(wb.db_path) as db:
                    errors = noteprotocol.response_errors("plan", edit.get("id"), response, plan, productionnotes.context(db, eid))
                if errors:
                    return errors
                for locs in (edit.get("whereIds", []), edit.get("obsoleteWhereIds", []), response.get("whereIds", [])):
                    if not isinstance(locs, list) or any(not isinstance(i, str) or i not in allowed for i in locs):
                        return ["登记修改须使用本场实际落点"]
                if set(edit.get("whereIds", [])) - set(response.get("whereIds", [])) - set(edit.get("obsoleteWhereIds", [])):
                    return ["原落点须保留或明确列为失效"]
                retained = set(boardnotes.locations(old)) - set(response.get("whereIds", [])) - set(edit.get("obsoleteWhereIds", []))
                if retained and old.get("status") != response["status"]:
                    return ["其他落点仍在使用原分工，请核对整条提醒的转交范围"]
        errors = validate(answer)
        if errors:
            return errors
        # A reviewer may inspect a same-scene handoff allowed by the original
        # acceptance scope. It never widens the writer's assignment.
        if answer.get("action") == "consult" and any(sid not in (same_scene or segments) for sid in answer["segments"]):
            return ["只复看本场实际受影响的段和衔接点"]
        if answer.get("action") == "revise" and any(sid not in segments for sid in (answer.get("segments") or [])):
            return ["裁决只能点名本场拍摄段"]
        if any(sid not in allowed for op in (answer.get("referenceOps") or []) for sid in op["shots"]):
            return ["引用修改只能点名本场镜头"]
        if (multiple and (answer.get("localEdit") or {}).get("field") == "shots"
                and not answer.get("shotFields")):
            return ["多处分场的点名镜头修改须通过 shotFields 列出可改字段"]
        if answer.get("action") == "revise" and any(sid not in segments for sid in (answer.get("wholeSegments") or [])):
            return ["整段重排范围须属于本场"]
        if any(sid not in segments for sid in (answer.get("segmentFields") or {})):
            return ["点名修改的段字段须属于本场"]
        if not answer.get("shotFields"):
            return []
        return shot_scope_errors(plan, segments, answer["shotFields"])

    before = material.get("before", {})
    after = material.get("after", {})
    first_review = kind == "采用决定" and not before and not after
    locations = [s["id"] for s in plan["segments"]] if first_review else list(dict.fromkeys([*before, *after]))

    def registration(answer):
        edit = answer.get("reminderEdit") or answer.get("localEdit") or {}
        return edit if edit.get("field") == boardnotes.FIELD and edit.get("expectedResponse") else None

    def single_scene(sc, answer, stamp):
        edit = registration(answer)
        if edit:
            answer = dict(answer, sceneNoteEdits=[edit], sceneReasons={sc: answer["reason"]})
            if answer.get("segments"):
                answer.pop("reminderEdit", None)
                if answer.get("localEdit") == edit:
                    answer.pop("localEdit")
        return answer, stamp

    # Pure reminder-registration acceptance with unchanged manuscript: compact single call.
    if (
        material.get("reminderEvidence")
        and not material.get("manuscriptChanged")
        and before
        and len(compact_scenes := planscenes.locate_targets_to_scenes(plan, None, locations)) == 1
        and not material.get("sceneNoteEdits")
        and before == after
        and not material.get("sourceOnly")
        and not material.get("referenceDrifts")
        and not material.get("bindingExecution")
        and all(set(boardnotes.locations(r)) <= set(locations) for r in plan.get(boardnotes.FIELD, []))
        and set(material.get("otherChanges", {})) == {"productionNoteResponses"}
    ):
        compact = {
            k: material[k]
            for k in (
                "version",
                "stage",
                "requested",
                "repairInstruction",
                "otherChanges",
                "directorDecisions",
            )
            if k in material
        } | {"checkedSegments": locations, "manuscriptUnchanged": True, "reviewScene": compact_scenes[0]}
        from .productionnotes import scoped_handoff
        compact["directorDecisions"] = [d for d in compact.get("directorDecisions",[])
                                            if not d.get("scenes") or compact_scenes[0] in d["scenes"]]
        if material.get("productionHandoff"):
            compact["productionHandoff"] = scoped_handoff(material["productionHandoff"],{compact_scenes[0]})
        if plan.get(boardnotes.FIELD):
            compact[boardnotes.FIELD] = boardnotes.project(plan[boardnotes.FIELD], set(locations))
        check = lambda answer: validate_scene(answer, locations)
        if marketing:
            answer, stamp = productfacts.ruling(wb, cid, eid, "plan", version, kind, instruction, compact, check, actions)
        else:
            answer, stamp = wb._continuous_bounded_json(cid, kind, vid, instruction, compact, check, stage="plan")
        return single_scene(compact_scenes[0], answer, stamp)

    script_hint = dict(
        scenes=material.get("scriptScenes") or (material.get("upstream") or {}).get("issueScenes") or [],
        shootingSegments=material.get("scriptSegments") or (material.get("upstream") or {}).get("issueShootingSegments") or [],
    )
    resolved = planscenes.resolve_plan_scenes(plan, script_hint)
    issue_targets = [_issue_object_id(iss) for iss in (material.get("issues") or []) if _issue_object_id(iss)]
    issue_scenes = set(planscenes.locate_targets_to_scenes(plan, script_hint, issue_targets)) if issue_targets else set()
    loc_set = set(locations)
    scene_groups = []
    for u in resolved["scenes"]:
        sc = u["sceneId"]
        sids = [sid for sid in u["segmentIds"] if sid in loc_set]
        if not sids and sc in issue_scenes:
            sids = list(u["segmentIds"])
        if sids:
            scene_groups.append((sc, sids))

    if not scene_groups:
        if first_review:
            from .errors import Rejected
            raise Rejected("分镜未能对应到分场，请核对当前稿的拍摄段和来源场号")
        if marketing:
            return productfacts.ruling(wb, cid, eid, "plan", version, kind, instruction, material, validate, actions)
        return wb._continuous_bounded_json(cid, kind, vid, instruction, material, validate, stage="plan")

    def decide(group, stopped=None):
        sc, sids = group
        packet = _build_scene_ruling_packet(material, plan, candidates, sc, sids, resolved)
        if material.get("sceneReasons"):
            packet["question"] = material["sceneReasons"].get(sc, "")
        sc_instruction = instruction + f" 本次仅裁决分场 {sc}，严禁跨分场对照或以他场内容作为退修依据。"
        check = lambda answer: validate_scene(answer, sids, len(scene_groups) > 1, resolved["byScene"][sc]["segmentIds"])
        object_id = vid if len(scene_groups) == 1 and not marketing else f"{vid}:scene:{sc}"
        if marketing:
            ans, b = productfacts.ruling(wb, cid, eid, "plan", version, kind, sc_instruction, packet, check, actions,
                                         object_id=object_id)
        else:
            options = dict(scene_stop=stopped) if stopped is not None else {}
            ans, b = wb._continuous_bounded_json(cid, kind, object_id, sc_instruction, packet, check, stage="plan", **options)
        return sc, sids, ans, b

    if len(scene_groups) > 1 and not marketing:
        from .continuous_judgments import ResumeSceneSerially
        from .parallelunits import ordered_pair_map
        try:
            decisions = ordered_pair_map(scene_groups, decide, ordered_start=True)
        except ResumeSceneSerially:
            # All issued judgments have now finished. Reuse successful receipts
            # and leave provider switches/retries to the ordinary queue owner.
            decisions = [decide(group) for group in scene_groups]
        wb._continuous_checkpoint(cid)
    else:
        decisions = [decide(group) for group in scene_groups]

    if len(decisions) == 1:
        sc, _, answer, b = decisions[0]
        return single_scene(sc, answer, b)

    per_scene = [(sc, sids, a) for sc, sids, a, _ in decisions]
    bases = [f"{sc}:{b}" for sc, _, _, b in decisions]
    consult_items = [(sc, sids, a) for sc, sids, a in per_scene if a.get("action") == "consult"]
    revise_items = [(sc, sids, a) for sc, sids, a in per_scene if a.get("action") == "revise"]

    if consult_items:
        merged_segs = list(dict.fromkeys(
            seg for sc, sids, a in consult_items for seg in (a.get("segments") or sids)
        ))
        merged_reason = "；".join(f"{sc}：{a['reason']}" for sc, _, a in consult_items)
        return dict(action="consult", segments=merged_segs, reason=merged_reason, sceneDecisions={sc: a for sc, _, a in per_scene}), "|".join(bases)

    if revise_items:
        body_items = [(sc, sids, a) for sc, sids, a in revise_items
                      if not (a.get("referenceOps") and a.get("manuscriptChange") is False)
                      and not (registration(a) and not a.get("segments"))]
        merged_segs = list(dict.fromkeys(
            seg for sc, sids, a in (body_items or revise_items)
            for seg in (a.get("segments") or ([] if registration(a) else sids))
        ))
        merged_ops = [op for _, _, a in revise_items for op in (a.get("referenceOps") or [])]
        merged_anchors = [anc for _, _, a in revise_items for anc in (a.get("anchors") or [])]
        merged_reason = "；".join(f"{sc}：{a['reason']}" for sc, _, a in revise_items)
        combined = dict(
            action="revise",
            segments=merged_segs,
            reason=merged_reason,
            sceneDecisions={sc: a for sc, _, a in per_scene},
        )
        if merged_ops:
            combined["referenceOps"] = merged_ops
            combined["manuscriptChange"] = any(a.get("manuscriptChange", True) for _, _, a in revise_items)
        if merged_anchors:
            combined["anchors"] = merged_anchors
        shot_fields = {shot: fields for _, _, answer in revise_items for shot, fields in (answer.get("shotFields") or {}).items()}
        if shot_fields:
            combined["shotFields"] = shot_fields
        required = {shot: fields for _, _, answer in revise_items
                    for shot, fields in (answer.get("requiredShotFields") or {}).items()}
        if required:
            combined["requiredShotFields"] = required
        segment_fields = {sid: fields for _, _, answer in body_items for sid, fields in (answer.get("segmentFields") or {}).items()}
        if segment_fields:
            combined["segmentFields"] = segment_fields
        whole = [sid for _, _, answer in revise_items for sid in (answer.get("wholeSegments") or [])]
        if whole:
            combined["wholeSegments"] = list(dict.fromkeys(whole))
        if len(revise_items) == 1 and revise_items[0][2].get("localEdit"):
            combined["localEdit"] = revise_items[0][2]["localEdit"]
        edits = [registration(a) for _, _, a in revise_items if registration(a)]
        if edits:
            combined["sceneNoteEdits"] = edits
            combined["sceneReasons"] = {sc: a["reason"] for sc, _, a in revise_items}
            if body_items:
                combined["reason"] = "；".join(f"{sc}：{a['reason']}" for sc, _, a in body_items)
                if combined.get("localEdit") in edits:
                    combined.pop("localEdit")
            elif not merged_ops:
                combined["localEdit"] = edits[0]
        return combined, "|".join(bases)

    merged_reason = "；".join(f"{sc}：{a['reason']}" for sc, _, a in per_scene)
    return dict(action="adopt", reason=merged_reason, sceneDecisions={sc: a for sc, _, a in per_scene}), "|".join(bases)


def ruling_material(wb, cid, material, plan, candidates):
    """Legacy entry kept for callers needing single-scene filtered material without calling a summary model."""
    before = material.get("before", {})
    after = material.get("after", {})
    units = material.get("issueDetails", {})
    locations = list(dict.fromkeys([*before, *after, *(s["id"] for s in units.get("segments", []))]))
    script_hint = dict(
        scenes=material.get("scriptScenes") or (material.get("upstream") or {}).get("issueScenes") or [],
        shootingSegments=material.get("scriptSegments") or (material.get("upstream") or {}).get("issueShootingSegments") or [],
    )
    resolved = planscenes.resolve_plan_scenes(plan, script_hint)
    issue_targets = [_issue_object_id(iss) for iss in (material.get("issues") or []) if _issue_object_id(iss)]
    issue_scenes = set(planscenes.locate_targets_to_scenes(plan, script_hint, issue_targets)) if issue_targets else set()
    loc_set = set(locations)
    scene_groups = []
    for u in resolved["scenes"]:
        sc = u["sceneId"]
        sids = [sid for sid in u["segmentIds"] if sid in loc_set]
        if not sids and sc in issue_scenes:
            sids = list(u["segmentIds"])
        if sids:
            scene_groups.append((sc, sids))
    if len(scene_groups) == 1:
        sc, sids = scene_groups[0]
        return _build_scene_ruling_packet(material, plan, candidates, sc, sids, resolved)
    return material


def write_local(wb, run, task, manifest, entries):
    """Checkpoint per-segment patches and ingest one combined candidate through the normal validation."""
    import json
    from . import contracts, localrevision as lr, prompts
    from .db import dumps, transaction
    from .executors.base import ExecOutcome, ExecRequest
    from .replyformat import bind_writing_reply, document_to_internal, scoped_changes
    from .storage import canonical
    from .usageaccounting import record_dispatch_breakdown

    scope = manifest["localEdit"]
    data = json.loads(next(e["text"] for e in entries if e["role"] == "local_material"))
    segments = [s["id"] for s in data["segments"]]
    expected = scope.get("expectedResponse") or {}
    registration = scope["field"] == lr.NOTES
    target = wb._continuous_version(run["base_version_id"])
    quotes = list(scope.get("confirmedEvidence", []))
    if registration and expected and expected.get("status") == "applied":
        # Expert already confirmed 'applied' with exact whereIds on this manuscript.
        # Backfill any missing verbatim quotes directly from the current manuscript
        # in code instead of dispatching a writer LLM to copy-paste prose.
        shots_by_id = {s["id"]: s for s in target.get("shots", []) if isinstance(s, dict) and s.get("id")}
        segs_by_id = {s["id"]: s for s in target.get("segments", []) if isinstance(s, dict) and s.get("id")}
        for loc in expected.get("whereIds") or []:
            source = shots_by_id.get(loc) or (
                [segs_by_id[loc], *(s for s in target.get("shots", []) if s.get("segment") == loc)]
                if loc in segs_by_id
                else None
            )
            if not source:
                continue
            already = any(
                e.get("whereId") == loc
                and any(lr.pn.contains_quote(t, e.get("quote")) for t in lr.prose(source))
                for e in quotes
            )
            if not already:
                first_text = next((t.strip() for t in lr.prose(source) if isinstance(t, str) and t.strip()), "")
                if first_text:
                    quotes.append(dict(whereId=loc, quote=first_text[:120]))
    confirmed = bool(registration and expected)
    if not confirmed and len(segments) < 2:
        return None
    basis = lr.digest(
        [
            "segment-patch",
            run["base_version_id"],
            scope,
            manifest["localBasis"],
            task["goal"],
        ]
    )
    document = wb._document_mode(run, task)
    collected = {}
    findings = []
    outcome = ExecOutcome(ok=True)
    for number, sid in enumerate([] if confirmed else segments, 1):
        with transaction(wb.db_path) as db:
            if db.execute("SELECT status FROM run WHERE id=?", (run["id"],)).fetchone()[0] != "running":
                return []
            db.execute(
                "INSERT OR REPLACE INTO prompt_segment_progress VALUES(?,?,?,?)",
                (run["id"], basis, sid, len(segments)),
            )
            cached = db.execute(
                "SELECT fields FROM prompt_segment_result WHERE task_id=? AND basis=? AND segment=?",
                (task["id"], basis, sid),
            ).fetchone()
        packet = local_slice(data, sid, target)
        allowed = {sid, *(s["id"] for s in packet["shots"])}
        local = dict(scope, whereIds=[i for i in scope.get("whereIds", []) if i in allowed])
        if registration:
            locations = [i for i in expected.get("whereIds", []) if i in allowed]
            if expected and (not locations or expected["status"] != "applied"):
                continue
            packet = dict(
                segments=packet["segments"],
                shots=packet["shots"],
                note=data["notes"],
                locations=locations,
                reason=expected.get("reason", task["goal"]),
            )
            trailer = (
                "按专家已经确认的落点抄录本段对应原句，提交 productionNoteResponses 数组，唯一一行只需 evidence 数组，每项含 whereId 和 quote。"
            )
            if not expected:
                trailer = "逐段核实旧派单中的提醒。只提交 productionNoteResponses 一行，reason 写本段具体事实，evidence 列出已落实落点的 whereId 与逐字 quote；本段无落点则为空。由汇总步骤决定整体登记。"
        else:
            packet = lr.shot_writer_material(local, packet)
            trailer = "只改 editScope 点名的本段镜头和段字段，交 shots 或 segments 修改行，每行含原 id，只写有改动的字段。"
        writable = [lr.NOTES] if registration else [name for name, ids in packet["editScope"].items() if ids]
        scoped = [
            dict(role="local_material", name=sid, text=dumps(packet)),
            dict(role="request", name="本轮修改", text=task["goal"]),
        ]
        trailer += prompts.draft_trailer(
            "plan",
            scoped,
            mode="document" if document else "changes",
            writable_fields=writable,
        )
        if cached:
            fields = json.loads(cached[0])
        else:
            work = wb.store.run_dir(run["id"]) / f"plan-patch-{number:02d}" / "work"
            work.mkdir(parents=True, exist_ok=True)
            prompt = prompts.prompt_from(scoped, trailer, run["purpose"], document=document)
            request = ExecRequest(
                run["id"],
                run["purpose"],
                "draft",
                prompt,
                None if document else contracts.writing_schema(),
                run["session_mode"],
                work,
                run["requested_model"],
                run["requested_effort"],
                int(wb.get_setting("executor_timeout", 600)),
                [],
                manifest.get("executorConnection", {}),
            )
            repair = manifest.get("segmentRepair") or {}
            if repair.get("segment") == sid and repair.get("error"):
                request.prompt = wb._format_repair_prompt(
                    prompt, repair.get("previousResponse"), [repair["error"]]
                )
            from . import corrections
            last_attempt = corrections.unit_limit(manifest, sid)
            first_attempt = corrections.unit_start(work, run, manifest, sid, basis)
            for attempt in range(first_attempt, last_attempt+1):
                request.attempt = attempt
                from .savedreply import take_unit
                replaying = "_savedUnit" in manifest
                outcome = take_unit(manifest,basis,sid)
                if outcome is None:
                    record_dispatch_breakdown(
                        work,
                        f"{sid}-a{attempt}",
                        scoped,
                        prompt=request.prompt,
                        images=[],
                        is_format_repair=attempt > 1,
                    )
                    outcome = wb._send_run_request(run, task, manifest, request)
                if not outcome.ok and outcome.error_class != "schema":
                    return wb._finish(
                        run["id"],
                        "waiting_quota" if outcome.error_class == "quota" else "failed",
                        reason=outcome.error_class,
                        diagnostic=sid + "：" + outcome.diagnostic,
                        outcome=outcome,
                    )
                decoded = False
                try:
                    if not outcome.ok:
                        raise ValueError(outcome.diagnostic)
                    body = outcome.structured
                    reply = (
                        document_to_internal(run, task, body, writable=("shots", "segments", lr.NOTES))
                        if (document or replaying) and "changes" not in body
                        else bind_writing_reply(run, task, body)
                    )
                    changes = scoped_changes(reply["changes"], writable)
                    errors = contracts.validate(dict(reply, changes=changes))
                    if errors:
                        raise ValueError("；".join(errors))
                    fields = {r["field"]: json.loads(r["value"]) for r in changes}
                    if len(fields) != len(changes):
                        raise ValueError("同一字段重复修改")
                    decoded = True
                    if registration:
                        evidence_rows = fields[lr.NOTES][0]["evidence"]
                        sources = {s["id"]: s for s in packet["shots"]}
                        sources[sid] = [*packet["segments"], *packet["shots"]]
                        if not expected:
                            locations = [r["whereId"] for r in evidence_rows]
                            if not set(locations) <= allowed:
                                raise ValueError("只能提交本段落点")
                            finding = fields[lr.NOTES][0]["reason"]
                            if not isinstance(finding, str) or not finding.strip():
                                raise ValueError("请说明本段实际落实情况")
                        for loc in locations:
                            acceptable_ids = {loc} | ({s["id"] for s in packet["shots"]} if loc == sid else set())
                            if not any(
                                e.get("whereId") in acceptable_ids
                                and any(lr.pn.contains_quote(t, e.get("quote")) for t in lr.prose(sources[loc]))
                                for e in evidence_rows
                            ):
                                raise ValueError("缺少本段原句：" + loc)
                        fields = dict(evidence=[e for e in evidence_rows if e["whereId"] in locations])
                        if not expected:
                            fields["finding"] = finding
                    else:
                        # Keep only this segment's authorized rows in the checkpoint, too.
                        fields = lr.scoped_shot_patch(fields, local, packet)
                        lr.merge(
                            target,
                            fields,
                            local,
                            dict(shots=packet["shots"]),
                            None,
                            "plan",
                        )
                    break
                except (
                    ValueError,
                    KeyError,
                    IndexError,
                    TypeError,
                    AttributeError,
                ) as exc:
                    if not corrections.unit_failure(work, run, manifest, sid, basis, attempt, exc,
                                                    decoded=decoded, checks=getattr(exc, "checks", None)):
                        previous = outcome.structured
                        raw = work.parent / f"raw-response-{attempt}.txt"
                        if previous is None and raw.is_file():
                            previous = raw.read_text()
                        (wb.store.run_dir(run["id"]) / "segment-repair.json").write_bytes(
                            canonical(
                                dict(segment=sid, error=str(exc), previousResponse=previous, formatOnly=False)
                            )
                        )
                        return wb._finish(
                            run["id"],
                            "failed",
                            reason="分段分镜校验失败",
                            diagnostic=sid + "：" + str(exc),
                            outcome=outcome,
                        )
                    request.prompt = wb._format_repair_prompt(prompt, outcome.structured, [str(exc)])
            with transaction(wb.db_path) as db:
                if db.execute("SELECT status FROM run WHERE id=?", (run["id"],)).fetchone()[0] != "running":
                    return []
                db.execute(
                    "INSERT OR REPLACE INTO prompt_segment_result VALUES(?,?,?,?)",
                    (task["id"], basis, sid, dumps(fields)),
                )
            corrections.unit_passed(work, run, manifest, sid, basis, attempt)
        if registration:
            quotes.extend(fields["evidence"])
            if not expected:
                findings.append(dict(segment=sid, finding=fields["finding"]))
        else:
            # Checkpoints written by an earlier worker may still include a read-only neighbour.
            for name, rows in lr.scoped_shot_patch(fields, local, packet).items():
                collected.setdefault(name, []).extend(rows)
    if registration and not expected:
        # Legacy orders lack a decided disposition. Finish the existing writing task
        # using verified quotations and findings, without replaying all raw segments.
        summary = dict(
            notes=data["notes"],
            previous=data["responses"],
            assignments=data["assignments"],
            segmentFindings=findings,
            evidence=quotes,
        )
        return dict(
            entries=[
                dict(e, text=dumps(summary)) if e["role"] == "local_material" else e
                for e in entries
                if e["role"] != "format_repair_source"
            ]
        )
    if registration:
        collected = {lr.NOTES: [dict(expected, evidence=quotes)]}
    outcome.structured = document_to_internal(run, task, collected, writable=tuple(collected))
    errors = wb._precheck(run, task, "draft", outcome.structured)
    if errors:
        return wb._finish(
            run["id"],
            "failed",
            reason="整稿校验失败",
            diagnostic="；".join(errors),
            outcome=outcome,
        )
    (wb.store.run_dir(run["id"]) / "result.json").write_bytes(canonical(outcome.structured))
    return wb._ingest(run["id"], "draft", outcome, 0)
