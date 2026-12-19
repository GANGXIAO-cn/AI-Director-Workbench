"""Evidence for expert-ordered revisions of an independently reviewed manuscript."""
import difflib
import json
import re

from . import timeline
from .db import connect
from .decisions import decision_entries
from .materialcontext import material_context
from .storage import canonical, sha256_bytes


PLAN_THRESHOLD = (
    "仅在必拍动作或锁定台词漏写、给错角色、指定参考图错绑或与适用锁定规则直接矛盾时，点名本场具体段镜返修。"
    "文字估时、空间几何猜测、辅助备注措辞差异与审美偏好均放行。不得据此扩时。复验只查原硬伤。"
)


def assessment(db, vid):
    row = db.execute(
        """SELECT detail,reason FROM ai_decision WHERE ref=? AND kind='expert_judgment'
                        AND reverted_at IS NULL AND json_extract(detail,'$.recordKind') IS NULL ORDER BY rowid DESC LIMIT 1""",
        (vid,),
    ).fetchone()
    if row:
        detail = json.loads(row["detail"])
        if detail.get("acceptance"):
            evidence=detail['acceptance']
            latest=db.execute("SELECT id FROM ai_decision WHERE ref=? AND kind='expert_judgment' AND json_extract(detail,'$.recordKind')='reference_edit' AND reverted_at IS NULL ORDER BY rowid DESC LIMIT 1",(vid,)).fetchone()
            if latest and evidence.get('bindingExecution',{}).get('decisionId')!=latest[0]:return None
            if evidence.get('bindingBasis'):
                from . import referenceops
                version=db.execute('SELECT v.content,a.episode_id FROM version v JOIN artifact a ON a.id=v.artifact_id WHERE v.id=?',(vid,)).fetchone()
                if referenceops.binding_basis(db,version['episode_id'],json.loads(version['content']),evidence['checked'])!=evidence['bindingBasis']:return None
            receipt = dict(detail["acceptance"], reason=row["reason"], decision=detail["decision"])
            receipt.pop("sourceBasis", None)
            return receipt
    return None


def acceptance(db, vid):
    receipt = assessment(db, vid)
    return receipt if receipt and receipt["decision"] == "adopt" else None


def stress_story_order(db, base, run_id, step):
    """Recover the expert's 06 order from the command that created this repair plan."""
    if step.get("stage") != "story" or step.get("action") != "revise" or step["basis"].get("story") != base["id"]:
        return None
    order = db.execute("""
        SELECT d.id,d.detail,p.issues FROM repair_run rr
        JOIN repair_plan p ON p.id=rr.plan_id
        JOIN ai_decision d ON d.ref=p.report_version_id AND d.episode_id=p.episode_id
        JOIN command c ON c.command_id=d.continuous_id || ':stress-repair:' || json_extract(d.detail,'$.decisionId')
        WHERE rr.run_id=? AND p.id=? AND d.kind='choose_option' AND d.reverted_at IS NULL
          AND c.kind='start_repair_plan' AND json_extract(c.result,'$.planId')=p.id
    """, (run_id, step["planId"])).fetchone()
    if not order:
        return None
    choices = {c["issueId"]: c for c in json.loads(order["detail"])["choices"] if not c.get("waive")}
    instructions, anchors = [], []
    for item in json.loads(order["issues"]):
        if item["stage"] != "story" and "story" not in item.get("alsoStages", []):
            continue
        key = item["id"]
        if key not in choices or key not in step["keys"]:
            return None
        issue, option = item["issue"], item["option"]
        evidence = issue.get("evidence", "")
        instructions.append("。".join(filter(None, [key, issue.get("problem"), evidence,
                                                  option.get("repairScope"), option["proposal"], choices[key]["reason"]])))
        if evidence:
            anchors.append(evidence)
    if not instructions:
        return None
    inherited = acceptance(db, base["id"])
    root = inherited["firstReviewId"] if inherited else None
    first = db.execute("""
        SELECT r.id,r.run_id,r.version_id,v.display_no FROM review r JOIN version v ON v.id=r.version_id
        WHERE v.artifact_id=? AND coalesce(r.scope,'')='' AND (r.id=? OR (? IS NULL AND r.version_id=?))
        ORDER BY r.pass_no DESC LIMIT 1
    """, (base["artifact_id"], root, root, base["id"])).fetchone()
    if first:
        return dict(id=order["id"], reason="\n".join(instructions)), dict(anchors=anchors), first
    return None


def repair_order(wb, db, version, cursor):
    """Only follow the actual ordered writing run (and its internal preparation)."""
    current = version
    while current["base_id"]:
        base = wb._version_of(db, current["base_id"], version["artifact_id"])
        rid = current["source_run_id"]
        if rid:
            run = db.execute(
                "SELECT r.*,t.goal FROM run r JOIN task t ON t.id=r.task_id WHERE r.id=?", (rid,)
            ).fetchone()
            if not run or run["base_version_id"] != base["id"]:
                return None
            manifest, digest = wb.store.load_manifest(run["manifest_relpath"])
            if digest != run["input_hash"]:
                from .errors import Rejected

                raise Rejected("返修任务的输入记录指纹不符")
            if manifest.get("repairStep"):
                order = stress_story_order(db, base, rid, manifest["repairStep"])
                return (base, *order, manifest) if order else None
            rows = db.execute(
                """SELECT * FROM ai_decision WHERE ref=? AND kind='expert_judgment'
                                 AND reverted_at IS NULL ORDER BY rowid DESC""",
                (base["id"],),
            )
            for order in rows:
                detail = json.loads(order["detail"])
                if detail.get("decision") != "revise":
                    continue
                marker = manifest.get("repairDecision")
                if marker != order["id"]:
                    # Pre-existing repair tasks froze the expert's verbatim instruction.
                    if marker or ("保留已定角色、事件因果和导演要求。具体问题：" + order["reason"]) not in run["goal"]:
                        continue
                root = (detail.get("acceptance") or {}).get("firstReviewId") or (
                    detail.get("review") or {}
                ).get("id")
                first = db.execute(
                    """SELECT r.id,r.run_id,r.version_id,v.display_no FROM review r JOIN version v ON v.id=r.version_id
                                      WHERE r.id=? AND v.artifact_id=? AND coalesce(r.scope,'')=''""",
                    (root, version["artifact_id"]),
                ).fetchone()
                if first:
                    return base, order, detail, first, manifest
                return None
            # An automated structure correction can wrap the ordered revision.
            if rid not in cursor.get("ownedRuns", []) or not run["goal"].startswith(
                ("按结构错误修正：", "保留已登记的制作补充，修订候选正文", "两条补充在各自场次成立；保留正文事实")
            ):
                return None
        elif current["id"] not in cursor.get("ownedVersions", []):
            return None
        current = base
    return None


def indexed(items):
    return {item["id"]: item for item in items if isinstance(item, dict) and "id" in item}


def text_changes(before, after):
    # Include adjacent sentences as reading context, including for single-paragraph synopses.
    parts = lambda text: re.split(r"(?<=[。！？\n])|(?<=[.!?])(?=\s)", text)
    old, new = parts(before), parts(after)
    changes = []
    for group in difflib.SequenceMatcher(None, old, new, autojunk=False).get_grouped_opcodes(1):
        changes.append(
            dict(
                before="".join(old[group[0][1] : group[-1][2]]),
                after="".join(new[group[0][3] : group[-1][4]]),
            )
        )
    return changes


def changed_fields(before, after, exclude=()):
    changes = {}
    for key in sorted((before.keys() | after.keys()) - set(exclude)):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        if isinstance(old, str) and isinstance(new, str):
            changes[key] = text_changes(old, new)
        elif (
            isinstance(old, list)
            and isinstance(new, list)
            and all(isinstance(x, dict) and "id" in x for x in old + new)
        ):
            changes[key] = changed_fields(indexed(old), indexed(new))
            if list(indexed(old)) != list(indexed(new)):
                changes[key]["orderChange"] = dict(before=list(indexed(old)), after=list(indexed(new)))
        else:
            changes[key] = dict(before=old, after=new)
    return changes


def plan_units(plan):
    return timeline.ordered_segment_units(plan)


def source_basis(units, refs, script):
    lines = indexed(script.get("shootingSegments", []))
    scenes = indexed(script.get("scenes", []))
    by_shot = {}
    for ref in refs.values():
        for shot in ref["shots"]:
            by_shot.setdefault(shot, []).append((ref["assetVersionId"], ref.get("role")))
    result = {}
    for sid, unit in units.items():
        scene_ids = {s.get("origin", {}).get("scene") for s in unit["shots"]}
        if sid in lines:
            scene_ids.add(lines[sid].get("sceneId"))
        result[sid] = sha256_bytes(
            canonical(
                dict(
                    script=lines.get(sid),
                    scenes=[scenes[i] for i in sorted(i for i in scene_ids if i in scenes)],
                    references={s["id"]: sorted(by_shot.get(s["id"], [])) for s in unit["shots"]},
                )
            )
        )
    return result


def original_basis(wb, run_id, units):
    snapshot = wb.run_manifest(run_id)
    if not snapshot["matches"]:
        from .errors import Rejected

        raise Rejected("首审输入记录指纹不符")
    manifest = snapshot["manifest"]
    values = {
        e["role"]: json.loads(wb.store.read_blob(e["sha256"]))
        for e in manifest["inputs"]
        if e["role"] in ("adopted_script", "material_use_conclusions")
    }
    refs = {r["assetVersionId"]: r["reference"] for r in values.get("material_use_conclusions", [])}
    return source_basis(units, refs, values.get("adopted_script") or {})


def plan_changes(wb, db, eid, old, new, requested, first_run, previous_basis, *, registration_locations=None):
    before, after = plan_units(old), plan_units(new)
    refs = wb._plan_review_refs(db, eid, new)
    script = wb._adopted_content(db, eid, "script") or {}
    basis = source_basis(after, refs, script)
    previous_basis = previous_basis or original_basis(wb, first_run, before)
    order = list(dict.fromkeys([*after, *before]))
    checked = [
        s
        for s in order
        if s in requested or before.get(s) != after.get(s) or basis.get(s) != previous_basis.get(s)
    ]
    # Registration locations describe the receipt only. A changed source
    # requires verification solely where it actually changed.
    if registration_locations and not checked:
        requested = registration_locations
        checked = [s for s in order if s in requested]
    from . import planscenes
    resolved_after = planscenes.resolve_plan_scenes(new, script)
    resolved_before = planscenes.resolve_plan_scenes(old, script)
    seg_to_scene = {**resolved_before["segToScene"], **resolved_after["segToScene"]}
    edges = {}
    for side, unit_map in (("before", before), ("after", after)):
        seq = list(unit_map)
        for i, sid in enumerate(seq):
            if sid not in checked:
                continue
            sid_scene = seg_to_scene.get(sid)
            for edge, step in ((0, -1), (-1, 1)):
                other = (after if unit_map is before else before).get(sid, {}).get("shots", [])
                own = unit_map[sid]["shots"]
                if other and own and own[edge] == other[edge]:
                    continue
                j = i + step
                # Strictly prohibit cross-scene boundary shots: only include
                # adjacent segment handoffs within the same adopted scene.
                if 0 <= j < len(seq) and seq[j] not in checked and seg_to_scene.get(seq[j]) == sid_scene:
                    neighbor = unit_map[seq[j]]["shots"]
                    if neighbor:
                        shot = neighbor[-1 if step == -1 else 0]
                        handoff = edges.setdefault(shot["id"], dict(shot=shot, related=[], counterparts={}))
                        handoff["related"].append(sid)
                        if own:
                            handoff["counterparts"].setdefault(side, {})[sid] = own[edge]["id"]
    shot_ids = {s["id"] for sid in checked for s in after.get(sid, {}).get("shots", [])} | set(edges)
    used = [
        dict(ref, shots=[s for s in ref["shots"] if s in shot_ids])
        for ref in refs.values()
        if shot_ids.intersection(ref["shots"])
    ]
    scene_ids = {
        s.get("origin", {}).get("scene") for sid in checked for s in after.get(sid, {}).get("shots", [])
    }
    reference_only = [s for s in checked if s not in requested and before.get(s) == after.get(s)]
    payload = dict(
        requested=[s for s in checked if s in requested],
        manuscriptChanged=[s for s in checked if before.get(s) != after.get(s)],
        sourceOnly=reference_only,
        before={s: before[s] for s in checked if s in before},
        after={s: after[s] for s in checked if s in after},
        handoffs=[dict(e, related=sorted(set(e["related"]))) for e in edges.values()],
        references=material_context(db, eid, used),
        scriptSegments=[s for s in script.get("shootingSegments", []) if s["id"] in checked],
        scriptScenes=[s for s in script.get("scenes", []) if s["id"] in scene_ids],
        otherChanges=changed_fields(old, new, ("segments", "shots", "rhythmTable")),
        imageIds=[r["assetVersionId"] for r in used],
    )
    if old.get("rhythmTable") != new.get("rhythmTable"):
        payload["otherChanges"]["rhythmTable"] = text_changes(
            str(old.get("rhythmTable", "")), str(new.get("rhythmTable", ""))
        )
    if db is not None:
        from . import referenceops
        drifts = referenceops.plan_reference_drifts(db, eid, old, new, segment_ids=set(checked))
    else:
        drifts = timeline.shot_reference_drifts(old, new, segment_ids=set(checked))
    if drifts:
        payload["referenceDrifts"] = drifts
    record = dict(
        checked=checked,
        inherited=[s for s in after if s not in checked],
        handoffs=list(edges),
        sourceBasis=basis,
        sourceOnly=reference_only,
    )
    return payload, record


def target_fragments(doc, anchors):
    fragments = {}
    for field, value in doc.items():
        if isinstance(value, str):
            for sentence in re.split(r"(?<=[。！？\n])|(?<=[.!?])(?=\s)", value):
                if any(a in sentence or sentence.strip() and sentence.strip() in a for a in anchors):
                    fragments.setdefault(field, []).append(sentence)
        elif isinstance(value, list):
            for item in value:
                if not isinstance(item, dict) or "id" not in item:
                    continue
                if item["id"] in anchors:
                    fragments.setdefault(field, []).append(item)
                elif found := target_fragments(item, anchors):
                    fragments.setdefault(field, []).append(dict(id=item["id"], fields=found))
    return fragments


def registration_review(wb, db, eid, version):
    if version['origin'] != 'combined' or not version['base_id']:
        return None
    registration = db.execute(
        "SELECT command_id FROM command WHERE kind='registration' AND result=? ORDER BY rowid LIMIT 1",
        (json.dumps(version['id']),)).fetchone()
    if not registration:
        return None
    base = wb._version_of(db, version['base_id'], version['artifact_id'])
    old, new = json.loads(base['content']), json.loads(version['content'])
    field = 'productionNoteResponses'
    if any(old.get(key) != new.get(key) for key in old.keys() | new.keys() if key != field):
        return None
    # A later registration order is a new decision on the same base. It does
    # not invalidate the last accepted review or its frozen reference inputs.
    accepted = db.execute(
        """SELECT detail FROM ai_decision
           WHERE episode_id=? AND stage='plan' AND ref=? AND kind='expert_judgment'
           AND reverted_at IS NULL AND json_extract(detail,'$.decision')='adopt'
           AND json_extract(detail,'$.acceptance.firstReviewId') IS NOT NULL
           ORDER BY rowid DESC LIMIT 1""", (eid, base['id'])).fetchone()
    prior = json.loads(accepted['detail'])['acceptance'] if accepted else {}
    first = db.execute(
        """SELECT r.*, v.display_no FROM review r JOIN version v ON v.id=r.version_id
           WHERE v.artifact_id=? AND r.pass='plan' AND coalesce(r.scope,'')=''
           AND (r.version_id=? OR r.id=?) ORDER BY (r.version_id=?) DESC, r.pass_no DESC LIMIT 1""",
        (base['artifact_id'], base['id'], prior.get('firstReviewId'), base['id'])).fetchone()
    if not first:
        return None
    before = {canonical(r):r for r in old.get(field, []) if isinstance(r,dict)}
    after = {canonical(r):r for r in new.get(field, []) if isinstance(r,dict)}
    locations = set()
    for key in before.keys() ^ after.keys():
        item = before.get(key) or after[key]
        locations.update(item.get('whereIds') or [item.get('where')])
    requested = {s['segment'] for s in new['shots'] if s['id'] in locations}
    requested.update(s['id'] for s in new['segments'] if s['id'] in locations)
    previous = prior.get('sourceBasis') if first['id'] == prior.get('firstReviewId') else None
    payload, record = plan_changes(wb, db, eid, old, new, set(), first['run_id'], previous,
                                   registration_locations=requested)
    instruction = '核对此次登记涉及的位置，沿用原分镜首审。'
    # A binding-only operation can be followed by a same-edition registration
    # before acceptance. Preserve the actual shot receipt across that local save.
    if payload['sourceOnly']:
        bound = db.execute("""SELECT e.detail,o.reason FROM ai_decision e
            JOIN ai_decision o ON o.id=json_extract(e.detail,'$.orderId')
            WHERE e.ref=? AND e.reverted_at IS NULL AND o.reverted_at IS NULL
            AND json_extract(e.detail,'$.recordKind')='reference_edit'
            AND json_extract(o.detail,'$.manuscriptChange')=0 ORDER BY e.rowid DESC LIMIT 1""",
            (base['id'],)).fetchone()
        if bound:
            from . import referenceops
            execution = json.loads(bound['detail'])['execution']
            touched = {s['segment'] for s in new['shots'] if s['id'] in execution['shots']}
            if set(payload['sourceOnly']) <= touched:
                instruction = bound['reason']
                payload.update(bindingExecution=execution,previousReferences=material_context(
                    db,eid,list(execution['before'].values())))
                payload['imageIds']=list(dict.fromkeys([*payload['imageIds'],*execution['before']]))
                record.update(bindingExecution=execution,
                              bindingBasis=referenceops.binding_basis(db,eid,new,record['checked']))
    payload.update(version=version['id'], stage='plan', repairInstruction=instruction,
                   directorDecisions=[json.loads(e['text']) for e in decision_entries(db,eid,'plan')],
                   requirements=wb._kickoff(db,eid).get('settings_snapshot'))
    record.update(baseVersionId=base['id'], baseNumber=base['display_no'], orderId=registration[0],
                  firstReviewId=first['id'], firstNumber=first['display_no'], firstVersionId=first['version_id'],
                  instruction=instruction)
    return payload, record


def prepare(wb, cid, stage, vid):
    run = wb._continuous_record(cid)
    eid = run["episode_id"]
    with connect(wb.db_path) as db:
        version = db.execute("SELECT * FROM version WHERE id=?", (vid,)).fetchone()
        if stage=='plan':
            bound=db.execute("SELECT * FROM ai_decision WHERE ref=? AND kind='expert_judgment' AND json_extract(detail,'$.recordKind')='reference_edit' AND reverted_at IS NULL ORDER BY rowid DESC LIMIT 1",(vid,)).fetchone()
            if bound:
                from . import referenceops
                binding=json.loads(bound['detail'])
                order=db.execute('SELECT * FROM ai_decision WHERE id=?',(binding['orderId'],)).fetchone()
                detail=json.loads(order['detail'])
                root=(detail.get('acceptance') or {}).get('firstReviewId') or (detail.get('review') or {}).get('id')
                if not root:
                    # Old orders can omit the link even when this version was already accepted locally.
                    prior = db.execute("SELECT json_extract(detail,'$.acceptance.firstReviewId') FROM ai_decision "
                                       "WHERE ref=? AND kind='expert_judgment' AND reverted_at IS NULL "
                                       "AND json_extract(detail,'$.decision')='adopt' "
                                       "AND json_extract(detail,'$.acceptance.firstReviewId') IS NOT NULL "
                                       "ORDER BY rowid DESC LIMIT 1", (vid,)).fetchone()
                    if not prior:
                        prior = db.execute("SELECT id FROM review WHERE version_id=? AND pass='plan' AND scope='' "
                                           "ORDER BY pass_no DESC LIMIT 1", (vid,)).fetchone()
                    root = prior[0] if prior else None
                first=db.execute("SELECT r.*,v.display_no FROM review r JOIN version v ON v.id=r.version_id "
                                 "WHERE r.id=? AND v.artifact_id=? AND r.pass='plan' AND r.scope=''",
                                 (root,version['artifact_id'])).fetchone()
                if first:
                    new=json.loads(version['content'])
                    requested=[s['id'] for s in new['segments'] if any(sh['segment']==s['id'] and sh['id'] in binding['execution']['shots'] for sh in new['shots'])]
                    base=db.execute('SELECT * FROM version WHERE id=?',(detail.get('textBaseVersion') or vid,)).fetchone()
                    old=json.loads(base['content'])
                    if detail.get('textRevised'):requested=list(dict.fromkeys(requested+detail.get('segments',[])))
                    payload,record=plan_changes(wb,db,eid,old,new,requested,first['run_id'],(detail.get('acceptance') or {}).get('sourceBasis'))
                    payload.update(version=vid,stage=stage,repairInstruction=order['reason'],bindingExecution=binding['execution'],
                                   directorDecisions=[json.loads(e['text']) for e in decision_entries(db,eid,stage)],requirements=wb._kickoff(db,eid).get('settings_snapshot'))
                    before_refs=list(binding['execution']['before'].values())
                    payload['previousReferences']=material_context(db,eid,before_refs)
                    payload['imageIds']=list(dict.fromkeys(payload['imageIds']+[r['assetVersionId'] for r in before_refs]))
                    record.update(baseVersionId=base['id'],baseNumber=base['display_no'],orderId=order['id'],firstReviewId=first['id'],
                                  firstNumber=first['display_no'],firstVersionId=first['version_id'],instruction=order['reason'],
                                  bindingExecution=binding['execution'],bindingBasis=referenceops.binding_basis(db,eid,new,record['checked']))
                    return payload,record
            registration = registration_review(wb, db, eid, version)
            if registration:
                return registration
        order_info = repair_order(wb, db, version, run["cursor"])
        if not order_info:
            return None
        base, order, detail, first, manifest = order_info
        old, new = json.loads(base["content"]), json.loads(version["content"])
        requested = detail.get("segments") or manifest.get("planSegments") or []
        scene_edits = detail.get("sceneNoteEdits") if stage == "plan" else None
        if scene_edits:
            requested = list(requested)
            segs = {s["id"]: s["segment"] for s in new["shots"]}
            for edit in scene_edits:
                for loc in [*edit["expectedResponse"].get("whereIds", []), *edit.get("obsoleteWhereIds", [])]:
                    sid = segs.get(loc, loc)
                    if sid not in requested:
                        requested.append(sid)
        if stage == "plan" and not requested:
            from .planwriting import revision_plan_segments

            requested = revision_plan_segments(old, order["reason"])
        if stage == "plan":
            payload, record = plan_changes(
                wb,
                db,
                eid,
                old,
                new,
                requested,
                first["run_id"],
                (detail.get("acceptance") or {}).get("sourceBasis"),
            )
            if scene_edits:
                payload.update(sceneNoteEdits=scene_edits, sceneReasons=detail["sceneReasons"])
            targets = manifest.get("planShotFields") or detail.get("shotFields")
            if targets:
                original, current = indexed(old["shots"]), indexed(new["shots"])
                payload["shotFieldStatus"] = {
                    sid: dict(changed=[k for k in keys if original[sid].get(k) != current[sid].get(k)],
                              unchanged=[k for k in keys if original[sid].get(k) == current[sid].get(k)])
                    for sid, keys in targets.items() if sid in original and sid in current}
        else:
            changes = changed_fields(old, new)
            anchors = detail.get("anchors") or []
            payload = dict(
                changes=changes,
                targetsBefore=target_fragments(old, anchors),
                targetsAfter=target_fragments(new, anchors),
            )
            from . import manuscriptparts, manuscriptscope
            scope = manifest.get("manuscriptScope") or detail.get("manuscriptScope")
            if scope and stage in manuscriptparts.EARLY:
                scope = manuscriptparts.refine(stage, old, scope, order["reason"], anchors)
                payload["targetStatus"] = manuscriptscope.progress(stage, old, new, scope)
            visible_fields = set(changes) | set(payload["targetsBefore"]) | set(payload["targetsAfter"])
            record = dict(
                checked=sorted(visible_fields), inherited=[k for k in new if k not in visible_fields]
            )
            for key in ("scenes", "shootingSegments"):
                if key in changes and isinstance(changes[key], dict):
                    record["checked"] += list(changes[key])
            if not changes:
                payload["unchanged"] = True
                payload["instructionStatus"] = "指向的稿件内容没有发生变化；请对照上轮必改要求作出决定。"
        payload["directorDecisions"] = [json.loads(e["text"]) for e in decision_entries(db, eid, stage)]
        payload["requirements"] = wb._kickoff(db, eid).get("settings_snapshot")
        payload.update(version=vid, stage=stage, repairInstruction=order["reason"])
        record.update(
            baseVersionId=base["id"],
            baseNumber=base["display_no"],
            orderId=order["id"],
            firstReviewId=first["id"],
            firstNumber=first["display_no"],
            firstVersionId=first["version_id"],
            instruction=order["reason"],
        )
        return payload, record


def consult_material(material, answer):
    from . import planscenes

    ids = set(answer["segments"])
    parts = {k: {sid: v for sid, v in material[k].items() if sid in ids} for k in ("before", "after")}
    # Determine the single scene boundary for this consult/acceptance request.
    explicit_scene = answer.get("sceneId")
    seg_scene_map = {}
    for sg in material.get("scriptSegments") or []:
        if isinstance(sg, dict) and sg.get("id") and sg.get("sceneId"):
            seg_scene_map[sg["id"]] = sg["sceneId"]
    for side in ("before", "after"):
        for sid, group in (material.get(side) or {}).items():
            if sid not in seg_scene_map and isinstance(group, dict):
                sc = (group.get("segment") or {}).get("sceneId")
                if not sc:
                    for sh in group.get("shots") or []:
                        sc = (sh.get("origin") or {}).get("scene") if isinstance(sh.get("origin"), dict) else None
                        if sc:
                            break
                if sc:
                    seg_scene_map[sid] = sc
    for edge in material.get("handoffs") or []:
        shot = edge.get("shot") if isinstance(edge, dict) else None
        if isinstance(shot, dict) and shot.get("segment") and shot["segment"] not in seg_scene_map:
            sc = (shot.get("origin") or {}).get("scene") if isinstance(shot.get("origin"), dict) else None
            if isinstance(sc, str) and sc.strip():
                seg_scene_map[shot["segment"]] = sc.strip()
    active_scenes = {explicit_scene} if explicit_scene else {seg_scene_map[s] for s in ids if s in seg_scene_map}
    edges = [
        e for e in material["handoffs"]
        if (e["shot"]["segment"] in ids or ids.intersection(e["related"]))
        and (
            not active_scenes
            or seg_scene_map.get(e["shot"]["segment"]) in active_scenes
            or (seg_scene_map.get(e["shot"]["segment"]) is None and all(seg_scene_map.get(r) in active_scenes for r in e["related"] if r in seg_scene_map))
        )
    ]
    # A request may name only the neighbouring segment within the same scene.
    for side, selected in parts.items():
        boundary_ids = {}
        for edge in edges:
            if edge["shot"]["segment"] in ids:
                for sid, shot_id in edge["counterparts"].get(side, {}).items():
                    if sid not in ids and (not active_scenes or seg_scene_map.get(sid) in active_scenes):
                        boundary_ids.setdefault(sid, set()).add(shot_id)
        for sid, shot_ids in boundary_ids.items():
            selected[sid] = dict(segment={"id": sid}, shots=[
                shot for shot in material[side][sid]["shots"] if shot["id"] in shot_ids
            ])
    shots = [shot for group in parts["after"].values() for shot in group["shots"]] + [
        e["shot"] for e in edges
    ]
    shot_ids = {s["id"] for s in shots}
    scene_ids = active_scenes or {s.get("origin", {}).get("scene") for s in shots if isinstance(s.get("origin"), dict)}
    references = planscenes.dedupe_scene_references(material["references"], shot_ids)
    return dict(
        **parts,
        question=answer["reason"],
        sourceOnly=[s for s in material["sourceOnly"] if s in ids],
        segments=answer["segments"],
        handoffs=edges,
        scriptSegments=[s for s in material["scriptSegments"] if s["id"] in ids],
        scriptScenes=[s for s in material["scriptScenes"] if s["id"] in scene_ids],
        requirements=material["requirements"],
        directorDecisions=[
            d for d in (material.get("directorDecisions") or [])
            if not d.get("scenes") or scene_ids.intersection(d["scenes"])
        ],
        references=references,
        imageIds=[r["assetVersionId"] for r in references],
    )
