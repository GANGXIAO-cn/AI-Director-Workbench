"""Review 08 plan in scene-aligned batches with scoped images, system-owned IDs, and checkpoints."""
import json
from pathlib import Path

from . import contracts, formatrepair, prompts
from .db import connect, dumps, transaction
from .executors.base import ExecOutcome, ExecRequest
from .planwriting import group_batches
from .storage import canonical, sha256_bytes

MAX_SINGLE_PASS_SEGMENTS = 4
MAX_SINGLE_PASS_IMAGES = 8
MAX_REVIEW_BATCH_SEGMENTS = 4


def prepare_review_images(wb, entries, work):
    """Create transport copies after checkpoint matching; frozen sources stay intact."""
    from .imageassess import assess_attachment
    prepared, images = [], []
    for entry in entries:
        if not entry.get('binary'):
            prepared.append(entry)
            continue
        name = f"review-{len(images)+1:02d}-{Path(entry['name']).stem}"
        attachment = assess_attachment(name, wb.store.read_blob(entry['sha256']), preserve_detail=True)
        path = work / attachment['name']
        path.write_bytes(attachment['data'])
        images.append(path)
        # The prompt names the actual attachment; source hashes still refer to
        # the frozen originals, so transport compression cannot invalidate progress.
        prepared.append(dict(entry, name=attachment['name']))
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
    segments = plan.get("segments")
    if not isinstance(segments, list) or len(segments) <= 1:
        return False
    image_count = sum(1 for e in entries if e.get("binary"))
    return len(segments) > MAX_SINGLE_PASS_SEGMENTS or image_count > MAX_SINGLE_PASS_IMAGES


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
    all_segments: list[dict],
    batch: list[dict],
    batch_num: int,
    total_batches: int,
    script: dict | None,
) -> list[dict]:
    batch_ids = [s["id"] for s in batch]
    batch_id_set = set(batch_ids)
    all_shots = sorted(plan.get("shots") or [], key=lambda s: s.get("order", 0))
    batch_shots = [s for s in all_shots if s.get("segment") in batch_id_set]
    batch_shot_ids = {s["id"] for s in batch_shots if isinstance(s.get("id"), str)}
    batch_scenes = list(dict.fromkeys(
        sc for sc in (
            *(s.get("sceneId") for s in batch),
            *((sh.get("origin") or {}).get("scene") for sh in batch_shots if isinstance(sh.get("origin"), dict)),
        )
        if isinstance(sc, str) and sc.strip()
    ))
    batch_scene_set = set(batch_scenes)

    seg_order = [s["id"] for s in all_segments]
    first_pos = seg_order.index(batch_ids[0])
    last_pos = seg_order.index(batch_ids[-1])
    prev_seg_id = seg_order[first_pos - 1] if first_pos > 0 else None
    next_seg_id = seg_order[last_pos + 1] if last_pos + 1 < len(seg_order) else None
    prev_last = next((s for s in reversed(all_shots) if s.get("segment") == prev_seg_id), None) if prev_seg_id else None
    next_first = next((s for s in all_shots if s.get("segment") == next_seg_id), None) if next_seg_id else None

    plan_slice = dict(
        reviewBatch=f"{batch_num}/{total_batches}",
        reviewedSegments=batch_ids,
        episodeOutline=[
            {k: s[k] for k in ("id", "order", "sceneId", "strategy", "purpose") if k in s}
            for s in all_segments
        ],
        previousHandoff=_compact_shot_edge(prev_last),
        nextPreview=_compact_shot_edge(next_first),
        segments=[s for s in (plan.get("segments") or []) if isinstance(s, dict) and s.get("id") in batch_id_set],
        shots=batch_shots,
    )
    if plan.get("notes"):
        plan_slice["notes"] = plan["notes"]
    if plan.get("decisionNotes"):
        plan_slice["decisionNotes"] = plan["decisionNotes"]
    if plan.get("productionNoteResponses"):
        plan_slice["productionNoteResponses"] = plan["productionNoteResponses"]

    # Determine which bound images are actually used in this batch.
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
    batch_asset_ids: set[str] = set()
    scoped_conclusions = []
    for item in conclusions:
        if not isinstance(item, dict) or not isinstance(item.get("assetVersionId"), str):
            continue
        ref = item.get("reference") if isinstance(item.get("reference"), dict) else {}
        ref_shots = [sh for sh in (ref.get("shots") or []) if sh in batch_shot_ids]
        if ref_shots:
            vid = item["assetVersionId"]
            batch_asset_ids.add(vid)
            slim_item = dict(item, reference=dict(ref, shots=ref_shots))
            scoped_conclusions.append(slim_item)

    script_slice = None
    if isinstance(script, dict):
        scenes = script.get("scenes") or []
        scene_ids = [s.get("id") for s in scenes if isinstance(s, dict) and s.get("id")]
        neighbors = set()
        for idx, sc_id in enumerate(scene_ids):
            if sc_id in batch_scene_set:
                if idx > 0:
                    neighbors.add(scene_ids[idx - 1])
                if idx + 1 < len(scene_ids):
                    neighbors.add(scene_ids[idx + 1])
        neighbors -= batch_scene_set
        script_slice = dict(
            episodeOutline=[dict(id=s.get("id"), heading=s.get("heading", "")) for s in scenes if isinstance(s, dict)],
            neighborScenes=[
                dict(id=s.get("id"), heading=s.get("heading", ""), action=(s.get("action") or "")[:300])
                for s in scenes if isinstance(s, dict) and s.get("id") in neighbors
            ],
            scenes=[s for s in scenes if isinstance(s, dict) and (not batch_scene_set or s.get("id") in batch_scene_set)],
            shootingSegments=[
                sg for sg in (script.get("shootingSegments") or [])
                if isinstance(sg, dict) and sg.get("id") in batch_id_set
            ],
        )

    result = []
    for e in entries:
        role = e.get("role")
        if e.get("binary"):
            if not known_asset_ids:
                result.append(e)
            else:
                vid = _image_asset_id(e, known_asset_ids)
                if vid and vid in batch_asset_ids:
                    result.append(e)
            continue
        if role == "reviewed_version":
            result.append(dict(e, name=f"分镜-第{batch_num}批.json", text=dumps(plan_slice)))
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
    if not isinstance(raw_obs, list) or not raw_obs:
        raise ValueError("observations 须为非空数组")
    observations = []
    for item in raw_obs:
        if not isinstance(item, dict):
            raise ValueError("observations 每项须为对象")
        evidence = str(item.get("evidence") or "").strip()
        if not evidence:
            raise ValueError("observations 每项须有非空 evidence")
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
        raise ValueError("issues 须为数组")
    valid_categories = {"setting", "decision", "continuity", "clarity", "feasibility", "format", "source", "other"}
    issues = []
    for item in raw_issues:
        if not isinstance(item, dict):
            raise ValueError("issues 每项须为对象")
        reason = str(item.get("reason") or "").strip()
        if not reason:
            raise ValueError("issues 每项须有非空 reason")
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
    problems = contracts.validate(normalized)
    if problems:
        raise ValueError("；".join(problems))
    return normalized


def review_plan_segments(wb, run, task, manifest, entries):
    """Execute 08 plan review in scene-aligned batches and aggregate into one review receipt."""
    rid, tid = run["id"], task["id"]
    vid = run["target_version_id"]
    basis = sha256_bytes(canonical([(e["role"], e["name"], e["sha256"]) for e in entries]))

    reviewed_entry = next((e for e in entries if e.get("role") == "reviewed_version" and e.get("text")), None)
    if not reviewed_entry:
        return None
    plan = json.loads(reviewed_entry["text"])
    script_entry = next((e for e in entries if e.get("role") == "adopted_script" and e.get("text")), None)
    script = json.loads(script_entry["text"]) if script_entry else None

    all_segments = _plan_segments_with_scenes(plan, script)
    if len(all_segments) <= 1:
        return None
    batches = group_batches(all_segments, max_per_batch=MAX_REVIEW_BATCH_SEGMENTS)

    snapshot = wb._review_settings(task, manifest)
    valid_setting_keys = {s["key"] for s in snapshot}
    required_keys = [s["key"] for s in snapshot if s["strength"] == "required"]
    valid_decision_codes = set(wb._review_decisions(manifest))
    review_schema = contracts.review_content_schema("plan")

    saved_batches: list[dict] = []
    outcome = ExecOutcome(ok=True)
    executor = wb.executors[run["provider"]]

    for batch_num, batch in enumerate(batches, 1):
        batch_ids = [s["id"] for s in batch]
        batch_label = batch_ids[0] if len(batch_ids) == 1 else f"{batch_ids[0]}-{batch_ids[-1]}"
        with transaction(wb.db_path) as db:
            if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                return []
            db.execute(
                "INSERT OR REPLACE INTO prompt_segment_progress VALUES(?,?,?,?)",
                (rid, basis, batch_label, len(all_segments)),
            )
            prior_rows = {
                r[0]: json.loads(r[1])
                for r in db.execute(
                    "SELECT segment,fields FROM prompt_segment_result WHERE task_id=? AND basis=?",
                    (tid, basis),
                ).fetchall()
            }
        if all(sid in prior_rows for sid in batch_ids):
            for sid in batch_ids:
                saved_batches.append(prior_rows[sid])
            continue

        scoped = _scoped_review_entries(entries, plan, all_segments, batch, batch_num, len(batches), script)
        work = wb.store.run_dir(rid) / f"review-batch-{batch_num:02d}" / "work"
        work.mkdir(parents=True, exist_ok=True)
        scoped_with_images, images = None, None
        def ensure_images():
            nonlocal scoped_with_images, images
            if images is None:
                scoped_with_images, images = prepare_review_images(wb, scoped, work)
            return scoped_with_images, images

        repair = manifest.get("segmentRepair", {})
        cross_run_format_only = (
            repair.get("segment") == batch_label
            and bool(repair.get("formatOnly"))
            and formatrepair.can_repair_format_only(
                repair.get("previousResponse"), failure_origin="envelope", kind="review"
            )
        )
        trailer = prompts.review_trailer(required_keys, stage="plan")
        trailer += (
            f"\n本次分批独审 08 分镜（第 {batch_num}/{len(batches)} 批），仅核查以下段号：{'、'.join(batch_ids)}。"
            "\n只审核本批提供的分镜与对应参考图，并结合 previousHandoff / nextPreview 检查前后接点连续性；"
            "不要因为其他批次未在本批展开而判“材料截断”或要求补齐其他批次。"
            "\nobservations 与 issues 的 objectId 填本批实际段号或镜号；版本号等系统字段由工作台统一核验填充。"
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
        for attempt in (1, 2):
            with connect(wb.db_path) as db:
                if db.execute("SELECT status FROM run WHERE id=?", (rid,)).fetchone()[0] != "running":
                    return []
            request.attempt = attempt
            outcome = wb._send_run_request(run, task, manifest, request)
            if not outcome.ok and outcome.error_class != "schema":
                return wb._finish(
                    rid, "waiting_quota" if outcome.error_class == "quota" else "failed",
                    reason=outcome.error_class, diagnostic=f"{batch_label}：{outcome.diagnostic}", outcome=outcome,
                )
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
                if attempt == 2:
                    receipt = dict(segment=batch_label, error=err_text, previousResponse=previous, formatOnly=format_ok)
                    (wb.store.run_dir(rid) / "segment-repair.json").write_bytes(canonical(receipt))
                    return wb._finish(
                        rid, "failed", reason="分段独审校验失败",
                        diagnostic=f"{batch_label}：{exc}", outcome=outcome,
                    )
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
                return []
            first_sid = batch_ids[0]
            for sid in batch_ids:
                record = (
                    dict(decision=normalized["decision"], observations=normalized["observations"], issues=normalized["issues"])
                    if sid == first_sid
                    else dict(decision="pass", observations=[], issues=[])
                )
                saved_batches.append(record)
                db.execute(
                    "INSERT INTO prompt_segment_result VALUES(?,?,?,?) "
                    "ON CONFLICT(task_id,basis,segment) DO UPDATE SET fields=excluded.fields",
                    (tid, basis, sid, dumps(record)),
                )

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
