"""Review 08 plan one adopted scene (分场) at a time with strict scene isolation, deduped images, and checkpoints."""
import json
import re
from pathlib import Path

from . import boardnotes, contracts, formatrepair, planscenes, prompts
from .db import connect, dumps, transaction
from .executors.base import ExecOutcome, ExecRequest
from .storage import canonical, sha256_bytes, write_atomic

def prepare_review_images(wb, entries):
    """Resolve shared review versions after checkpoint matching."""
    from .requestimages import detail_image
    prepared, images = [], []
    for entry in entries:
        if not entry.get('binary'):
            prepared.append(entry)
            continue
        name = f"review-{len(images)+1:02d}-{Path(entry['name']).stem}"
        image = detail_image(wb.store, entry, name)
        images.append(image)
        # The prompt names the actual attachment; source hashes still refer to
        # the frozen originals, so transport compression cannot invalidate progress.
        prepared.append(dict(entry, name=image.name))
    return prepared, images


def _plan_segments_with_scenes(plan: dict, script: dict | None) -> list[dict]:
    script_scene_by_seg = {}
    if isinstance(script, dict):
        for seg in script.get("shootingSegments") or []:
            if isinstance(seg, dict) and isinstance(seg.get("id"), str) and isinstance(seg.get("sceneId"), str):
                script_scene_by_seg[seg["id"]] = seg["sceneId"]
    shots_by_seg: dict[str, list[dict]] = {}
    for shot in sorted(plan.get("shots") or [], key=lambda s: s.get("order", 0)):
        if isinstance(shot, dict) and isinstance(shot.get("segment"), str):
            shots_by_seg.setdefault(shot["segment"], []).append(shot)
    ordered = sorted(
        [s for s in (plan.get("segments") or []) if isinstance(s, dict) and isinstance(s.get("id"), str)],
        key=lambda s: s.get("order", 0),
    )
    out = []
    for idx, seg in enumerate(ordered, 1):
        sid = seg["id"]
        scene_id = script_scene_by_seg.get(sid)
        if not scene_id:
            for sh in shots_by_seg.get(sid, []):
                sc = (sh.get("origin") or {}).get("scene") if isinstance(sh.get("origin"), dict) else None
                if isinstance(sc, str) and sc.strip():
                    scene_id = sc.strip()
                    break
        out.append(dict(seg, order=idx, sceneId=scene_id))
    return out


def should_batch_plan_review(entries: list[dict]) -> bool:
    reviewed = next((e for e in entries if e.get("role") == "reviewed_version" and e.get("text")), None)
    if not reviewed:
        return False
    try:
        plan = json.loads(reviewed["text"])
    except (ValueError, TypeError):
        return False
    if not isinstance(plan, dict):
        return False
    if isinstance(plan.get("before"), dict) and isinstance(plan.get("after"), dict):
        return bool(plan["before"].keys() | plan["after"].keys())
    segments = plan.get("segments")
    return isinstance(segments, list) and len(segments) >= 1


def _image_asset_id(entry: dict, known_ids: set[str]) -> str | None:
    stem = Path(entry.get("name") or "").stem
    for vid in known_ids:
        if stem == vid or stem.endswith("-" + vid):
            return vid
    return None


def _compact_shot_edge(shot: dict | None) -> dict | None:
    if not isinstance(shot, dict):
        return None
    return {
        k: shot[k]
        for k in ("id", "segment", "duration_ms", "action", "camera", "continuity", "visibleRoles", "propStates", "origin")
        if k in shot
    }


def _scoped_review_entries(
    entries: list[dict],
    plan: dict,
    all_scene_ids: list[str],
    scene_unit: dict,
    batch_num: int,
    total_batches: int,
    script: dict | None,
) -> list[dict]:
    scene_id = scene_unit["sceneId"]
    batch = scene_unit["segments"]
    batch_ids = list(scene_unit["segmentIds"])
    batch_id_set = set(batch_ids)
    batch_shots = list(scene_unit["shots"])
    batch_shot_ids = set(scene_unit["shotIds"])

    # Strictly single-scene slice: never attach cross-scene boundary shots,
    # neighbor scenes, or other scenes' outlines/text/opinions.
    plan_slice = dict(
        reviewScene=scene_id,
        reviewBatch=f"{batch_num}/{total_batches}",
        reviewedSegments=batch_ids,
        segments=batch,
        shots=batch_shots,
    )
    scoped_notes = planscenes.filter_scene_notes(plan.get("notes"), scene_id, all_scene_ids)
    if scoped_notes:
        plan_slice["notes"] = scoped_notes
    location_ids = batch_shot_ids | batch_id_set | {scene_id}
    def local_position(text):
        return isinstance(text,str) and any(
            re.search(r'(?<![A-Za-z0-9_])'+re.escape(loc)+r'(?![A-Za-z0-9_])',text)
            for loc in location_ids)

    for field in ("decisionNotes", "productionNoteResponses"):
        records = []
        for record in plan.get(field, []):
            if not isinstance(record, dict):
                continue
            if field == "productionNoteResponses":
                records.extend(boardnotes.project([record], location_ids))
            else:
                # decisionNotes: keep only entries targeting this scene and trim cross-scene additionalEvidence
                where_val = record.get("where")
                raw_locs = record.get("whereIds") or ([where_val] if isinstance(where_val, str) and where_val else [])
                if isinstance(raw_locs, str):
                    raw_locs = [raw_locs]
                kept_locs = [i for i in raw_locs if local_position(i)]
                raw_add = record.get("additionalEvidence")
                kept_add = [
                    ev for ev in (raw_add if isinstance(raw_add, list) else [])
                    if isinstance(ev, dict) and local_position(ev.get("where"))
                ]
                if not kept_locs and not kept_add:
                    continue
                trimmed = dict(record)
                if not kept_locs:
                    trimmed.pop("whereIds",None)
                    trimmed.update(kept_add.pop(0))
                elif "whereIds" in trimmed:
                    trimmed["whereIds"]=kept_locs
                if isinstance(raw_add, list):
                    trimmed["additionalEvidence"] = kept_add
                records.append(trimmed)
        if records:
            plan_slice[field] = records

    # Determine which bound images are actually used in this scene; attach each
    # shared image at most once while preserving all matching shot IDs.
    conclusions_entry = next((e for e in entries if e.get("role") == "material_use_conclusions" and e.get("text")), None)
    conclusions = []
    if conclusions_entry:
        try:
            loaded = json.loads(conclusions_entry["text"])
            if isinstance(loaded, list):
                conclusions = loaded
        except (ValueError, TypeError):
            conclusions = []

    known_asset_ids = {c["assetVersionId"] for c in conclusions if isinstance(c, dict) and isinstance(c.get("assetVersionId"), str)}
    from .boardsegments import _scene_reference
    scoped_conclusions = [_scene_reference(ref, scene_id, all_scene_ids)
                          for ref in planscenes.dedupe_scene_references(conclusions, batch_shot_ids)]
    batch_asset_ids = {c["assetVersionId"] for c in scoped_conclusions}

    script_slice = None
    if isinstance(script, dict):
        scenes = script.get("scenes") or []
        script_slice = dict(
            scenes=[s for s in scenes if isinstance(s, dict) and s.get("id") == scene_id],
            shootingSegments=[
                sg for sg in (script.get("shootingSegments") or [])
                if isinstance(sg, dict) and sg.get("id") in batch_id_set
            ],
        )

    # Pre-dispatch guardrail: verify no cross-scene content leaked into the packet.
    planscenes.assert_single_scene_scope(
        scene_id,
        dict(plan_slice, scriptScenes=(script_slice or {}).get("scenes", [])),
        all_scene_ids,
    )

    result = []
    seen_binary_vids: set[str] = set()
    for e in entries:
        role = e.get("role")
        if e.get("binary"):
            if not known_asset_ids:
                result.append(e)
            else:
                vid = _image_asset_id(e, known_asset_ids)
                if vid and vid in batch_asset_ids and vid not in seen_binary_vids:
                    seen_binary_vids.add(vid)
                    result.append(e)
            continue
        if role == "reviewed_version":
            result.append(dict(e, name=f"分镜-{scene_id}.json", text=dumps(plan_slice)))
            continue
        if role == "adopted_script" and script_slice is not None:
            result.append(dict(e, text=dumps(script_slice)))
            continue
        if role == "material_use_conclusions" and conclusions_entry is not None:
            if scoped_conclusions:
                result.append(dict(e, text=dumps(scoped_conclusions)))
            continue
        if role in ("accepted_image_issue", "provisional_image_issue"):
            name = e.get("name") or ""
            if not known_asset_ids or any(name.startswith(vid + "-") for vid in batch_asset_ids):
                result.append(e)
            continue
        if role in ("director_decisions", "director_decision") and e.get("text"):
            try:
                dec = json.loads(e["text"])
                if isinstance(dec, list):
                    kept_dec = [
                        item for item in dec
                        if isinstance(item, dict)
                        and (item.get("scope") == "episode" or not item.get("scenes") or scene_id in item.get("scenes"))
                    ]
                    if not kept_dec:
                        continue
                    result.append(dict(e, text=dumps(kept_dec)))
                    continue
                if isinstance(dec, dict):
                    dec_scenes = dec.get("scenes")
                    if dec.get("scope") != "episode" and isinstance(dec_scenes, list) and dec_scenes and scene_id not in dec_scenes:
                        continue
            except (ValueError, TypeError):
                pass
        result.append(e)
    return result


def _normalize_batch_review(
    raw: dict,
    *,
    run_id: str,
    input_hash: str,
    version_id: str,
    batch_seg_ids: list[str],
    valid_setting_keys: set[str],
    valid_decision_codes: set[str],
) -> dict:
    """Enforce all system-owned identifiers and normalize one batch's review payload."""
    if not isinstance(raw, dict):
        raise ValueError("独审回包须为 JSON 对象")
    default_obj = batch_seg_ids[0]
    raw_obs = raw.get("observations")
    problems = []
    if not isinstance(raw_obs, list) or not raw_obs:
        problems.append("observations 须为非空数组")
        raw_obs = []
    observations = []
    for n, item in enumerate(raw_obs, 1):
        if not isinstance(item, dict):
            problems.append(f"第 {n} 条 observations 每项须为对象")
            continue
        evidence = str(item.get("evidence") or "").strip()
        if not evidence:
            problems.append(f"第 {n} 条 observations 每项须有非空 evidence")
            continue
        obj_id = str(item.get("objectId") or default_obj).strip() or default_obj
        unit = item.get("unit") if item.get("unit") in ("paragraph", "scene", "shot", "segment", "grid_cell") else "segment"
        anchor = str(item.get("anchor") or obj_id).strip() or obj_id
        observations.append(dict(
            objectId=obj_id,
            versionId=version_id,
            unit=unit,
            anchor=anchor,
            evidence=evidence,
        ))

    raw_issues = raw.get("issues", [])
    if not isinstance(raw_issues, list):
        problems.append("issues 须为数组")
        raw_issues = []
    valid_categories = {"setting", "decision", "continuity", "clarity", "feasibility", "format", "source", "other"}
    issues = []
    for n, item in enumerate(raw_issues, 1):
        if not isinstance(item, dict):
            problems.append(f"第 {n} 条 issues 每项须为对象")
            continue
        reason = str(item.get("reason") or "").strip()
        if not reason:
            problems.append(f"第 {n} 条 issues 每项须有非空 reason")
            continue
        loc = item.get("location") if isinstance(item.get("location"), dict) else {}
        obj_id = str(loc.get("objectId") or default_obj).strip() or default_obj
        unit = loc.get("unit") if loc.get("unit") in ("paragraph", "scene", "shot", "segment", "grid_cell") else "segment"
        anchor = str(loc.get("anchor") or obj_id).strip() or obj_id
        evidence = str(loc.get("evidence") or reason).strip() or reason
        cat = item.get("category") if item.get("category") in valid_categories else "other"
        setting_id = item.get("settingId")
        if setting_id is not None:
            setting_id = str(setting_id).strip() or None
        if setting_id not in valid_setting_keys:
            setting_id = None
            if cat == "setting":
                cat = "other"
        issue_decision = item.get("decision") if item.get("decision") in ("return", "uncertain") else "return"
        clean_issue = dict(
            location=dict(objectId=obj_id, versionId=version_id, unit=unit, anchor=anchor, evidence=evidence),
            category=cat,
            settingId=setting_id,
            decision=issue_decision,
            reason=reason,
        )
        if cat == "decision":
            did = item.get("decisionId")
            if isinstance(did, str) and did.strip() in valid_decision_codes:
                clean_issue["decisionId"] = did.strip()
            else:
                clean_issue["category"] = "other"
        issues.append(clean_issue)

    raw_decision = raw.get("decision")
    if not issues:
        decision = "pass"
    elif raw_decision in ("return", "uncertain"):
        decision = raw_decision
    elif all(i["decision"] == "uncertain" for i in issues):
        decision = "uncertain"
    else:
        decision = "return"

    normalized = {
        "schemaVersion": 1,
        "kind": "review",
        "runId": run_id,
        "inputFingerprint": input_hash,
        "reviewedVersionId": version_id,
        "pass": "plan",
        "decision": decision,
        "observations": observations,
        "issues": issues,
    }
    if not problems:
        problems = contracts.validate(normalized)
    if problems:
        raise ValueError("；".join(problems))
    return normalized


def review_plan_segments(wb, run, task, manifest, entries):
    """Review each adopted scene (分场) independently and combine saved opinions without calling a summary model."""
    rid, tid = run["id"], task["id"]
    vid = run["target_version_id"]
    basis = sha256_bytes(canonical([(e["role"], e["name"], e["sha256"]) for e in entries]))

    reviewed_entry = next((e for e in entries if e.get("role") == "reviewed_version" and e.get("text")), None)
    if not reviewed_entry:
        return None
    plan = json.loads(reviewed_entry["text"])
    if plan.get(boardnotes.FIELD):
        with connect(wb.db_path) as db:
            plan[boardnotes.FIELD] = boardnotes.with_saved_parts(db, vid, plan[boardnotes.FIELD])
    script_entry = next((e for e in entries if e.get("role") == "adopted_script" and e.get("text")), None)
    script = json.loads(script_entry["text"]) if script_entry else None

    differential = "before" in plan and "after" in plan
    if differential:
        units = {**plan["before"], **plan["after"]}
        synth_plan = dict(
            segments=[u["segment"] for u in units.values() if isinstance(u, dict) and isinstance(u.get("segment"), dict)],
            shots=[sh for u in units.values() if isinstance(u, dict) for sh in (u.get("shots") or [])],
        )
        diff_script = dict(
            scenes=plan.get("scriptScenes") or (script or {}).get("scenes") or [],
            shootingSegments=plan.get("scriptSegments") or (script or {}).get("shootingSegments") or [],
        )
        resolved = planscenes.resolve_plan_scenes(synth_plan, diff_script)
        # Older frozen inputs named the image without its ID. Match those by source bytes.
        hashes = {v: wb.asset_version(v)['sha256'] for v in plan.get('imageIds', []) or
                  [r['assetVersionId'] for r in plan['references']]}
    else:
        resolved = planscenes.resolve_plan_scenes(plan, script)

    scene_units = resolved["scenes"]
    if not scene_units:
        return None
    all_scene_ids = resolved["sceneOrder"]

    snapshot = wb._review_settings(task, manifest)
    valid_setting_keys = {s["key"] for s in snapshot}
    required_keys = [s["key"] for s in snapshot if s["strength"] == "required"]
    review_schema = contracts.review_content_schema("plan")

    from .parallelunits import ordered_pair_map, pause_requested, requeue_paused

    class SceneFailure(Exception):
        def __init__(self, label, reason, diagnostic, outcome, receipt=None):
            super().__init__(f"{label}：{diagnostic}")
            self.label, self.reason, self.diagnostic = label, reason, diagnostic
            self.outcome, self.receipt = outcome, receipt

    class SceneStopped(Exception):
        pass

    class ScenePause(Exception):
        pass

    def before_dispatch(db, stopped):
        if stopped.is_set() or db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
            raise SceneStopped()
        if pause_requested(db, rid):
            raise ScenePause()

    def _log_scene_event(event: dict):
        log_path = wb.store.run_dir(rid) / "scene-review-events.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fp:
            fp.write(dumps(event) + "\n")

    def review_scene(item, stopped):
        batch_num, scene_unit = item
        scene_id = scene_unit["sceneId"]
        batch_ids = list(scene_unit["segmentIds"])
        cache_key = planscenes.scene_cache_key(scene_id)
        batch_label = scene_id
        with transaction(wb.db_path) as db:
            before_dispatch(db, stopped)
            db.execute(
                "INSERT OR REPLACE INTO prompt_segment_progress VALUES(?,?,?,?)",
                (rid, basis, cache_key, len(scene_units)),
            )
            prior_rows = {
                r[0]: json.loads(r[1])
                for r in db.execute(
                    "SELECT segment,fields FROM prompt_segment_result WHERE task_id=? AND basis=?",
                    (tid, basis),
                ).fetchall()
            }
        # Only reuse scene-level cached results; legacy per-segment records never
        # mark the whole scene as reviewed.
        if cache_key in prior_rows:
            _log_scene_event(dict(kind="cache_reuse", sceneId=scene_id, runId=rid))
            return prior_rows[cache_key], None

        if differential:
            from . import revisionreview
            packet = revisionreview.consult_material(
                dict(plan, requirements=plan.get('requirements', {}),
                     directorDecisions=plan.get('directorDecisions', [])),
                dict(segments=batch_ids, sceneId=scene_id, reason='核对本场实际改动及场内接点'),
            )
            packet.update(
                reviewScene=scene_id,
                reviewedSegments=batch_ids,
                otherChanges={k: v for k, v in plan.get('otherChanges', {}).items() if k != boardnotes.FIELD},
                referenceDrifts=[d for d in plan.get('referenceDrifts', []) if d.get('segment') in batch_ids],
            )
            if boardnotes.FIELD in plan.get("otherChanges", {}):
                with connect(wb.db_path) as db:
                    doc = json.loads(db.execute("SELECT content FROM version WHERE id=?", (vid,)).fetchone()[0])
                    notes = boardnotes.with_saved_parts(db, vid, doc.get(boardnotes.FIELD, []))
                packet[boardnotes.FIELD] = boardnotes.project(notes, set(batch_ids) | set(scene_unit["shotIds"]))
            used = {hashes[v] for v in packet['imageIds'] if v in hashes}
            seen_hashes: set[str] = set()
            scoped = []
            for e in entries:
                if e.get('role') == 'reviewed_version':
                    scoped.append(dict(e, name=f"分镜-{scene_id}.json", text=dumps(packet)))
                elif e.get('binary'):
                    if e['sha256'] in used and e['sha256'] not in seen_hashes:
                        seen_hashes.add(e['sha256'])
                        scoped.append(e)
                else:
                    scoped.append(e)
        else:
            scoped = _scoped_review_entries(entries, plan, all_scene_ids, scene_unit, batch_num, len(scene_units), script)
        from .productionnotes import scene_entries
        scoped = list(scene_entries(scoped,{scene_id}))
        valid_decision_codes = {d["code"] for e in scoped if e.get("role")=="director_decisions"
                                for d in json.loads(e["text"]) if isinstance(d,dict) and d.get("code")}
        work = wb.store.run_dir(rid) / f"review-scene-{batch_num:02d}" / "work"
        work.mkdir(parents=True, exist_ok=True)
        scoped_with_images, images = None, None
        def ensure_images():
            nonlocal scoped_with_images, images
            if images is None:
                scoped_with_images, images = prepare_review_images(wb, scoped)
            return scoped_with_images, images

        repair = manifest.get("segmentRepair", {})
        from . import corrections
        first_attempt = corrections.unit_start(work, run, manifest, batch_label, basis)
        correction_path = work.parent / "pending-correction.json"
        if correction_path.is_file() and not manifest.get("_savedUnit"):
            correction = json.loads(correction_path.read_bytes())
            if (correction["basis"], correction["segment"]) == (basis, batch_label):
                first_attempt, repair = max(first_attempt, correction.get("attempt", 2)), correction
        cross_run_format_only = (
            repair.get("segment") == batch_label
            and bool(repair.get("formatOnly"))
            and formatrepair.can_repair_format_only(
                repair.get("previousResponse"), failure_origin="envelope", kind="review"
            )
        )
        trailer = prompts.review_trailer(required_keys, stage="plan")
        trailer += (
            f"\n本次按分场独立独审 08 分镜（第 {batch_num}/{len(scene_units)} 场：{scene_id}），"
            f"覆盖本场全部拍摄段：{'、'.join(batch_ids)}。"
            "\n只审核本场提供的剧本、本场全部拍摄段和镜头及本场实际用图；同场内跨拍摄段动作可连起来判断。沿用已定场景布局，空间或表演冲突只在点名镜头调整机位、动作或引用。"
            "\n严禁跨分场推测或要求其他场内容，不要因为其他场未在本场展开而判“材料截断”。"
            "\nobservations 与 issues 的 objectId 填本场实际段号、镜号或场号；版本号等系统字段由工作台统一核验填充。"
            "\n必须直接返回符合 JSON Schema 的单个 JSON 对象，不要输出 Markdown 标题或普通散文报告。"
            f"\n运行号：{rid}\n输入指纹：{run['input_hash']}\n被审版本：{vid}"
        )
        if cross_run_format_only:
            full_prompt = None
            req_images = []
            initial_prompt = formatrepair.build_format_only_prompt(
                trailer, repair.get("previousResponse"), [repair["error"]]
            )
        else:
            scoped_imgs, loaded_images = ensure_images()
            full_prompt = prompts.prompt_from(scoped_imgs, trailer, "review", document=False)
            req_images = list(loaded_images)
            initial_prompt = (
                wb._format_repair_prompt(full_prompt, repair.get("previousResponse"), [repair["error"]])
                if repair.get("segment") == batch_label
                else full_prompt
            )

        request = ExecRequest(
            rid, "review", "review", initial_prompt, review_schema,
            run["session_mode"], work, run["requested_model"], run["requested_effort"],
            int(wb.get_setting("executor_timeout", 600)), req_images, manifest.get("executorConnection", {}),
        )

        normalized = None
        last_attempt = corrections.unit_limit(manifest, batch_label)
        for attempt in range(first_attempt, last_attempt + 1):
            with connect(wb.db_path) as db:
                before_dispatch(db, stopped)
            request.attempt = attempt
            from .savedreply import take_unit
            outcome = take_unit(manifest,basis,batch_label)
            if outcome is None:
                _log_scene_event(dict(kind="retry" if attempt > 1 else "first_review", sceneId=scene_id, runId=rid, attempt=attempt))
                outcome = wb._send_run_request(run, task, manifest, request)
            if not outcome.ok and outcome.error_class != "schema":
                raise SceneFailure(batch_label, outcome.error_class, outcome.diagnostic, outcome)
            try:
                if not outcome.ok:
                    raise ValueError(outcome.diagnostic)
                normalized = _normalize_batch_review(
                    outcome.structured,
                    run_id=rid,
                    input_hash=run["input_hash"],
                    version_id=vid,
                    batch_seg_ids=batch_ids,
                    valid_setting_keys=valid_setting_keys,
                    valid_decision_codes=valid_decision_codes,
                )
                break
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                previous = outcome.structured
                if previous is None:
                    raw = work.parent / f"raw-response-{attempt}.txt"
                    if raw.is_file():
                        previous = raw.read_text(encoding="utf-8")
                err_text = str(exc)
                if not outcome.ok:
                    failure_origin = "schema"
                elif any(tok in err_text for tok in ("observations", "evidence", "issues 每项须有非空 reason", "issues 须为对象")):
                    failure_origin = "content"
                else:
                    failure_origin = "envelope"
                format_ok = formatrepair.can_repair_format_only(
                    previous, failure_origin=failure_origin, kind="review"
                )
                if not corrections.unit_failure(work, run, manifest, batch_label, basis, attempt, exc,
                                                decoded=isinstance(outcome.structured, dict),
                                                checks=corrections.review_checks(outcome.structured), format_only=format_ok):
                    receipt = dict(segment=batch_label, error=err_text, previousResponse=previous, formatOnly=format_ok)
                    raise SceneFailure(batch_label, "分段独审校验失败", err_text, outcome, receipt)
                # If paused before correction or interrupted after acceptance
                # of attempt two, never submit the original first prompt again.
                write_atomic(correction_path, canonical(dict(basis=basis, segment=batch_label, attempt=attempt+1, error=err_text,
                                                             previousResponse=previous, formatOnly=format_ok)))
                if format_ok:
                    request.images = []
                    request.prompt = formatrepair.build_format_only_prompt(trailer, previous, [err_text])
                else:
                    scoped_imgs, loaded_images = ensure_images()
                    if full_prompt is None:
                        full_prompt = prompts.prompt_from(scoped_imgs, trailer, "review", document=False)
                    base_repair_prompt = (
                        initial_prompt
                        if not cross_run_format_only and repair.get("segment") == batch_label
                        else full_prompt
                    )
                    request.images = list(loaded_images)
                    request.prompt = wb._format_repair_prompt(base_repair_prompt, previous, [err_text])

        with transaction(wb.db_path) as db:
            if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                raise SceneStopped()
            record = dict(
                sceneId=scene_id,
                segments=batch_ids,
                decision=normalized["decision"],
                observations=normalized["observations"],
                issues=normalized["issues"],
            )
            db.execute(
                "INSERT INTO prompt_segment_result VALUES(?,?,?,?) "
                "ON CONFLICT(task_id,basis,segment) DO UPDATE SET fields=excluded.fields",
                (tid, basis, cache_key, dumps(record)),
            )
        corrections.unit_passed(work, run, manifest, batch_label, basis, attempt)
        return record, outcome

    from threading import Event
    ordered = list(enumerate(scene_units, 1))
    failures = {}
    deferred_path = wb.store.run_dir(rid) / "scene-pending-failure.json"

    def independent(item, stopped):
        try:
            return review_scene(item, stopped)
        except SceneFailure as error:
            failures[error.label] = error
            raise

    try:
        recovering = run["reason"] == "取回分段"
        if recovering and deferred_path.is_file():
            deferred = json.loads(deferred_path.read_bytes())
            if (deferred["runId"], deferred["basis"]) != (rid, basis):
                raise ValueError("分场回执不属于本次独审")
            pending, = [item for item in ordered if item[1]["sceneId"] == deferred["pending"]]
            review_scene(pending, Event())
            failed = ExecOutcome(False, error_class=deferred["reason"], quota_resets_at=deferred["quotaResetsAt"])
            raise SceneFailure(deferred["failed"], deferred["reason"], deferred["diagnostic"], failed, deferred["receipt"])
        if manifest.get("_savedUnit") or recovering or len(ordered) == 1:
            # A saved local response belongs to exactly one named scene.
            # Retrieve any in-flight response before an earlier unstarted scene.
            saved = (manifest.get("_savedUnit") or {}).get("segment")
            def priority(item):
                if saved:
                    return item[1]["sceneId"] != saved
                work = wb.store.run_dir(rid) / f"review-scene-{item[0]:02d}" / "work"
                return not any(work.glob("api-dispatch-*.json"))
            completed = {item[0]: review_scene(item, Event()) for item in sorted(ordered, key=priority)}
            results = [completed[index] for index, _ in ordered]
        else:
            results = ordered_pair_map(ordered, independent, ordered_start=True, before_dispatch=before_dispatch)
    except ScenePause:
        return requeue_paused(wb, rid)
    except SceneStopped:
        return []
    except SceneFailure as failure:
        pending = [e for e in failures.values() if e.reason == "submission_unknown"]
        if len(failures) == 2 and len(pending) == 1:
            failure = pending[0]
            ordinary, = [e for e in failures.values() if e is not failure]
            write_atomic(deferred_path, canonical(dict(
                runId=rid, basis=basis, pending=failure.label, failed=ordinary.label, reason=ordinary.reason,
                diagnostic=ordinary.diagnostic, receipt=ordinary.receipt, quotaResetsAt=ordinary.outcome.quota_resets_at)))
        # The progress row is also used to locate the retained repair response.
        # Another in-flight scene may have been dispatched or saved meanwhile.
        with transaction(wb.db_path) as db:
            if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                return []
            db.execute("UPDATE prompt_segment_progress SET current_segment=? WHERE run_id=?",
                       (planscenes.scene_cache_key(failure.label), rid))
            if failure.receipt:
                write_atomic(wb.store.run_dir(rid) / "segment-repair.json", canonical(failure.receipt))
            return wb._finish(rid, "waiting_quota" if failure.reason == "quota" else "failed",
                              reason=failure.reason, diagnostic=str(failure), outcome=failure.outcome, db=db)

    saved_batches = [record for record, _ in results]
    outcome = next((result for _, result in reversed(results) if result is not None), ExecOutcome(ok=True))

    observations = []
    issues = []
    seen_obs = set()
    seen_issues = set()
    for part in saved_batches:
        for obs in part.get("observations") or []:
            key = canonical(obs)
            if key not in seen_obs:
                seen_obs.add(key)
                observations.append(obs)
        for iss in part.get("issues") or []:
            key = canonical(iss)
            if key not in seen_issues:
                seen_issues.add(key)
                issues.append(iss)

    if not issues:
        final_decision = "pass"
    elif any(i.get("decision") == "return" for i in issues):
        final_decision = "return"
    else:
        final_decision = "uncertain"

    outcome.structured = {
        "schemaVersion": 1,
        "kind": "review",
        "runId": rid,
        "inputFingerprint": run["input_hash"],
        "reviewedVersionId": vid,
        "pass": "plan",
        "decision": final_decision,
        "observations": observations,
        "issues": issues,
    }
    errors = wb._precheck(run, task, "review", outcome.structured)
    if errors:
        return wb._finish(rid, "failed", reason="整稿独审校验失败", diagnostic="；".join(errors), outcome=outcome)
    (wb.store.run_dir(rid) / "result.json").write_bytes(canonical(outcome.structured))
    return wb._ingest(rid, "review", outcome, 0)
