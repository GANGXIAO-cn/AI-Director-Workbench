"""Evidence for a bounded extra text correction. Never grant an attempt from a changed error string."""
import json

from . import workflow
from .storage import canonical, sha256_bytes, write_atomic

TEXT_STAGES = {*workflow.ORDER, "publish"}
TEXT_PURPOSES = {"create", "revise", "parallel", "review", "cold_read", "comparison"}
EXCLUDED_DECISIONS = {"image_prompt_check", "image_prompt_revision", "素材提醒实图核验", "选图决定",
                      "旧修图操作补齐", "九宫格修图", "素材商品关联"}
EXHAUSTED = "原任务已补正两次，仍未通过"


def eligible(header):
    from .productfacts import LOOKUP
    return (header.get("stage") in TEXT_STAGES and header.get("purpose") in TEXT_PURPOSES
            and not any(header.get(key) for key in ("imageAssessment", "correctionOf", "singleCorrection",
                                                       "storyComparisonSource", "remake", "formatRepairOnly"))
            and header.get("judgmentKind") not in EXCLUDED_DECISIONS | {LOOKUP}
            and (not header.get("stageDialogue", {}).get("readOnly")
                 or bool(header.get("judgmentKind") or header.get("businessDecision"))))


def limit(header):
    if header.get("singleCorrection") or header.get("correctionOf") or header.get("_savedUnit"):
        return 0
    # No activation by retrying an old snapshot with the new worker.
    return 2 if header.get("correctionLimit") == 2 and eligible(header) else 1


def numbers(run):
    """Newest authorized reply first. Don't select a stray newer file on disk."""
    count = run["format_attempts"] if "format_attempts" in run.keys() else 0
    return range(min(int(count), 2) + 1, 0, -1)


def state(header, used, problems, *, progress=None, blocked=False):
    maximum = limit(header)
    can_send = bool(problems and not blocked and used < maximum and (used == 0 or progress))
    if not problems:
        why = "已通过"
    elif blocked:
        why = "需先核对依据或范围"
    elif used >= maximum:
        why = "本次可用补正次数已用完"
    elif used and not progress:
        why = "未核实有进展，不重复发送"
    else:
        why = progress or "首次集中补正"
    return dict(limit=maximum, used=used, remaining=max(0, maximum-used), allowed=can_send,
                reason=why, progress=progress)


def read_record(directory, number):
    path = directory / f"validation-attempt-{number}.json"
    if path.is_file():
        return json.loads(path.read_bytes())
    return {}


def save_record(directory, entry, run):
    entry.update(run=run["id"], input=run["input_hash"])
    path = directory / f"validation-attempt-{entry['attempt']}.json"
    write_atomic(path, canonical(entry))


def readable(raw):
    """Only complete, unambiguous structured replies are a recovered parsing prerequisite."""
    from .formatrepair import extract_complete_json
    if isinstance(raw, (dict, list)):
        return True
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        return isinstance(extract_complete_json(raw), (dict, list))
    except (ValueError, TypeError):
        return False


def locations(check):
    """Use validated object/field positions. Never count issue disappearance on a missing card."""
    return {(key, item.get("index"), field) for item in check.get("issues", [])
            if item["owner"] == "writer" for key in item["cards"] or [None] for field in item["fields"]}


def asset_progress(previous, current):
    if (not previous.get("correction") or not current.get("correction")
            or previous["received"] != previous["checked"] or current["received"] != current["checked"]
            or previous["received"] > current["received"]):
        return
    # The correction merger pins card identity and forbids other edits. Field errors
    # are recomputed on the entire merged candidate including other rows and prerequisites.
    resolved = locations(previous) - locations(current)
    if resolved:
        return "已逐项复核通过 " + str(len(resolved)) + " 处原问题"


def _field_proofs(stage, parsed):
    """Only compare positions a validator knows. Row numbers are presentation, never identity."""
    from . import shooting, storycheck
    facts = {}
    if stage == "story":
        for field in ("synopsis", "handoff", *storycheck.STORY_AIDS, "notes", "cast"):
            if field in parsed:
                value = parsed[field]
                # Deleting a table or an optional entry cannot earn an extra attempt.
                if isinstance(value, str) and value.strip():
                    facts[field] = not storycheck.check_story({"synopsis": "正文", field: value})
        return facts
    tables = {}
    if stage in workflow.ROW_FIELDS:
        field, name, keys = workflow.ROW_FIELDS[stage]
        tables[field] = name
    if stage == "script":
        tables.update(scenes="id", shootingSegments="id")
    if stage == "stress":
        tables.update(issues="id", options="issueId", productionNotes="id")
        for field in ("scope", "diagnosis"):
            if field in parsed:
                facts[field] = isinstance(parsed[field], str) and bool(parsed[field].strip())
    for field, name in tables.items():
        if field not in parsed:
            continue
        rows = parsed[field]
        if not isinstance(rows, list):
            facts[field] = False
            continue
        facts[field] = bool(rows) or stage == "stress"
        seen = set()
        for row in rows:
            key = row.get(name) if isinstance(row, dict) else None
            if not isinstance(key, str) or not key.strip() or key in seen:
                return None
            seen.add(key)
            pos = json.dumps([field, key], ensure_ascii=False)
            if stage in workflow.ROW_FIELDS:
                facts.update({pos+"."+k: bool(row.get(k)) for k in keys})
                if stage == "characters" and "identityRequired" in row:
                    facts[pos+".identityRequired"] = type(row["identityRequired"]) is bool
            elif stage == "stress":
                report = {"productionNotes": [], field: [row]}
                facts[pos] = not workflow.report_item_errors(report, report.get("issues"))
            elif field == "scenes":
                facts[pos+".action"] = isinstance(row.get("action"), str) and bool(row["action"].strip())
            elif field == "shootingSegments":
                facts[pos+".duration"] = not shooting.writing_problems(stage, {field: [row]})
    return facts


def shape(result, task, run=None):
    """Keep field proofs, never the manuscript, for comparison across attempts."""
    from . import contracts, stages
    if not isinstance(result, dict) or result.get("kind") not in ("draft", "review"):
        return {}
    if run is not None and (result.get("runId"), result.get("inputFingerprint")) != (run["id"], run["input_hash"]):
        return {}
    if result["kind"] == "review":
        schema = contracts.branch_schema("review", strict_review=False)
        errors = list(contracts.Draft202012Validator(schema).iter_errors(result))
        return dict(readable=True, schemaOK=not errors,
                    invalid=[list(err.absolute_path) for err in errors])
    changes = result.get("changes")
    if not isinstance(changes, list) or not changes:
        return {}
    stage, valid, invalid, seen = task["stage"], [], [], set()
    parsed = {}
    for item in changes:
        if not isinstance(item, dict) or item.get("targetId") != task["artifact_id"]:
            return {}
        field = item.get("field")
        if not isinstance(field, str) or field not in stages.WRITABLE[stage] or field in seen:
            return {}
        seen.add(field)
        try:
            value = stages.normalize(stage, field, item["value"])
        except (ValueError, TypeError, KeyError):
            invalid.append(field)
            continue
        if (stage, field) in stages.JSON_FIELDS and not isinstance(value, (list, dict)):
            invalid.append(field)
            continue
        valid.append(field)
        parsed[field] = value
    if run is not None and result.get("baseVersionId") != run["base_version_id"]:
        return {}
    checks = _field_proofs(stage, parsed)
    result = dict(readable=True, valid=valid, invalid=invalid, checks=checks)
    if checks and not invalid and run is not None and not run["base_version_id"]:
        from .manuscriptscope import ROW_FIELDS
        retained = {}
        for field, name in ROW_FIELDS.get(stage, {}).items():
            rows = parsed.get(field)
            if not rows or not isinstance(rows, list) or field not in checks:
                continue
            # A complete early draft still travels in its original format. Freeze
            # only verified siblings of a specifically identified defective row.
            saved = {}
            for item in rows:
                key = item[name]
                pos = json.dumps([field, key], ensure_ascii=False)
                if stage in workflow.ROW_FIELDS:
                    keys = workflow.ROW_FIELDS[stage][2] + (("identityRequired",) if "identityRequired" in item else ())
                    outcomes = [checks[pos+"."+k] for k in keys if pos+"."+k in checks]
                elif stage == "script":
                    outcomes = [checks[pos + (".action" if field == "scenes" else ".duration")]]
                else:
                    outcomes = [checks[pos]]
                if outcomes:
                    saved[key] = sha256_bytes(canonical(item)) if all(outcomes) else None
            if len(saved) == len(rows) and None in saved.values() and any(saved.values()):
                retained[field] = saved
        if retained:
            result["retained"] = retained
    return result


def retain_rows(directory, run, task, result, prior, *, source=None):
    """Restore untouched, independently validated rows from their own bound source replies."""
    from . import formatrepair, stages
    from .manuscriptscope import ROW_FIELDS
    from .replyformat import bind_writing_reply, document_to_internal
    scope = prior.get("evidence", {}).get("retained")
    if not scope or not isinstance(result, dict) or result.get("kind") != "draft":
        return False
    if source is None and (prior.get("run"), prior.get("input")) != (run["id"], run["input_hash"]):
        raise ValueError("上一份检查与原任务不符")
    stage = task["stage"]
    def columns(doc):
        return {c["field"]:c for c in doc.get("changes", []) if isinstance(c, dict)
                and isinstance(c.get("field"), str) and c["field"] in scope and "value" in c}

    inputs = columns(result)
    restored = False
    for field, hashes in scope.items():
        name = ROW_FIELDS[stage][field]
        if field not in inputs:
            raise ValueError(f"补正缺少原栏目 {field}，保留已核对内容")
        rows = stages.normalize(stage, field, inputs[field]["value"])
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get(name), str)
                                             for row in rows):
            raise ValueError(f"{field} 补正条目无法对应到原稿")
        latest = {row[name]: row for row in rows}
        if len(latest) != len(rows) or set(latest) != hashes.keys():
            raise ValueError(f"{field} 补正出现重号、缺交或越界，保留原条目")
        originals = {}
        order = None
        for number in ([0] if source is not None else range(1, prior["attempt"] + 1)):
            raw = formatrepair.extract_complete_json(source if source is not None else
                                                     (directory / f"raw-response-{number}.txt").read_text())
            if not isinstance(raw, dict):
                continue
            raw = raw.get("result", raw)
            if not isinstance(raw, dict):
                continue
            try:
                original = (bind_writing_reply(run, task, raw) if "changes" in raw else
                            document_to_internal(run, task, raw, writable=stages.WRITABLE[stage]))
                source_rows = stages.normalize(stage, field, columns(original)[field]["value"])
            except (KeyError, TypeError, ValueError):
                continue
            if not isinstance(source_rows, list) or any(not isinstance(x, dict) or not isinstance(x.get(name), str) for x in source_rows):
                continue
            ids = [x[name] for x in source_rows]
            if len(ids) != len(hashes) or set(ids) != hashes.keys():
                continue
            order = order or ids
            for item in source_rows:
                if hashes.get(item[name]) == sha256_bytes(canonical(item)):
                    originals[item[name]] = item
        if not order or any(value and key not in originals for key, value in hashes.items()):
            raise ValueError(f"{field} 原稿与已核对条目不符，不能合并")
        merged = [originals.get(key, latest[key]) for key in order]
        if canonical(rows) != canonical(merged):
            inputs[field]["value"] = json.dumps(merged, ensure_ascii=False)
            restored = True
    return restored


def verified_progress(previous, current):
    """Return a reason only for positive proof on the original scope."""
    if not previous or not current.get("problems") or current.get("phase") != "precheck":
        return
    before, after = previous.get("evidence", {}), current.get("evidence", {})
    if previous.get("unreadable") and after.get("readable"):
        return "原回复现已可读，已核对新增可查项"
    if current.get("assetCheck") is not None:
        return asset_progress(previous.get("assetCheck", {}), current["assetCheck"])
    original, latest = before.get("checks", {}), after.get("checks", {})
    if original is None or latest is None:
        return
    if not set(original).issubset(latest) or not set(before.get("valid", ())).issubset(after.get("valid", ())):
        return
    fixed = [key for key, ok in original.items() if ok is False and latest.get(key) is True]
    if fixed:
        return "已逐项复核通过 " + str(len(fixed)) + " 处原问题"
    if before.get("invalid") and after.get("schemaOK"):
        return "原回复已通过结构校验"
    if set(after.get("valid", ())) and any(k in after["valid"] for k in before.get("invalid", ())):
        return "已恢复原先无法读取的栏目"
    for field, rows in current.get("acceptedRows", {}).items():
        if any(row not in previous.get("acceptedRows", {}).get(field, []) for row in rows):
            return "已保留新核验通过的点名条目"
    prior = set(previous.get("missingFields", ()))
    pending = set(current.get("missingFields", ()))
    if prior and pending and pending < prior:
        return "已按原栏目核实补交内容"


def unit_limit(header, label):
    if header.get("_savedUnit") or header.get("segmentRepair", {}).get("segment") == label:
        return 1
    if header.get("singleCorrection") and not header.get("segmentRepair"):
        return 1
    # Other, never-started segments keep their own original allowance.
    return 1 + limit({k: v for k, v in header.items() if k != "singleCorrection"})


def unit_start(work, run, manifest, label, basis):
    """Return only a retained request for this run, unit and input. No global maximum over workers."""
    if manifest.get("_savedUnit"):
        return 1
    for attempt in range(unit_limit(manifest, label), 1, -1):
        for kind in ("intake", "api-dispatch"):
            path = work / f"{kind}-{attempt}.json"
            if not path.is_file():
                continue
            marker = json.loads(path.read_bytes())
            if (marker.get("runId"), marker.get("purpose")) != (run["id"], run["purpose"]):
                raise ValueError("分段回执与原任务不符")
            if attempt == 3:
                proof = read_record(work.parent, 2)
                if ((proof.get("run"), proof.get("input"), proof.get("basis"), proof.get("segment")) !=
                        (run["id"], run["input_hash"], basis, label) or not proof.get("decision", {}).get("allowed")
                        or not proof["decision"].get("progress")):
                    raise ValueError("第三份回稿缺少原段的补正依据")
            return attempt
    return 1


def unit_failure(work, run, manifest, label, basis, attempt, exc, *, decoded, checks=None, format_only=False):
    """Store per-batch evidence. A removed row, a new message or an unmeasured total earns nothing."""
    if manifest.get("_savedUnit"):
        return False
    maximum = unit_limit(manifest, label) - 1
    facts = dict(checks or {}, decoded=bool(decoded))
    issues = getattr(exc, "issues", [])
    problems = [i["message"] for i in issues] if issues else [str(exc)]
    fixed = []
    if attempt > 1:
        prior = read_record(work.parent, attempt-1)
        if (prior.get("run"), prior.get("input"), prior.get("basis"), prior.get("segment")) == (
                run["id"], run["input_hash"], basis, label):
            old = prior.get("checks", {})
            if all(key in facts for key, value in old.items() if value is not None):
                fixed = [key for key, ok in old.items() if ok is False and facts.get(key) is True]
    progress = ("已核验原先缺失或不合格的 " + str(len(fixed)) + " 项") if fixed else None
    choice = state(dict(manifest, singleCorrection=not maximum), attempt-1, problems, progress=progress)
    choice.update(limit=maximum, remaining=max(0, maximum+1-attempt),
                  allowed=bool(attempt <= maximum and (attempt == 1 or progress)))
    entry = dict(attempt=attempt, phase="precheck", basis=basis, segment=label, checks=facts, fixed=fixed,
                 issues=issues, problems=problems, decision=choice, formatOnly=format_only)
    save_record(work.parent, entry, run)
    return choice["allowed"]


def review_checks(raw):
    if not isinstance(raw, dict):
        return {}
    verified = {}
    for field, key in (("observations", "evidence"), ("issues", "reason")):
        rows = raw.get(field, [] if field == "issues" else None)
        verified[field] = isinstance(rows, list) and bool(rows or field == "issues")
        if isinstance(rows, list):
            counts = {}
            for item in rows:
                target = (item.get("location") or item) if isinstance(item, dict) else {}
                obj = target.get("objectId") if isinstance(target, dict) else None
                if not isinstance(obj, str) or not obj.strip():
                    continue
                identity = f"{field}.{obj}.{key}"
                counts[identity] = counts.get(identity, 0) + 1
                if counts[identity] == 1:
                    verified[identity] = bool(str(item.get(key) or "").strip())
                else:
                    # An ambiguous pair cannot be reconciled by list position.
                    verified.pop(identity, None)
    return verified


def business_checks(kind, answer):
    """Only count contract prerequisites. A different artistic choice is never evidence."""
    facts = {"decoded": isinstance(answer, dict)}
    if not facts["decoded"]:
        return facts
    if kind in ("采用决定", "返修验收", "复看后验收", "返修取舍"):
        facts["reason"] = isinstance(answer.get("reason"), str) and bool(answer["reason"].strip())
    return facts


def business_progress(previous, current):
    before, after = previous.get("checks", {}), current.get("checks", {})
    if not after.get("decoded"):
        return
    if before.get("decoded") is False:
        return "原回复可读，已核对业务必填项"
    if before.get("reason") is False and after.get("reason") is True:
        return "已核实补交决定理由"


def unit_passed(work, run, manifest, label, basis, attempt):
    if attempt <= 1 or manifest.get("_savedUnit"):
        return
    # Store just the successful check, not a second copy of the checkpoint.
    write_atomic(work.parent / "validation-complete.json", canonical(dict(
        run=run["id"], input=run["input_hash"], basis=basis, segment=label, attempt=attempt,
        phase="precheck", problems=[], decision=dict(used=attempt-1, allowed=False,
        limit=unit_limit(manifest, label)-1, remaining=unit_limit(manifest, label)-attempt,
        reason="本次检查已通过"))))


def _details(record):
    """Link the human-facing list to independent checked positions, including repeated text."""
    issues = (record.get("assetCheck") or {}).get("issues", []) or record.get("issues", [])
    rows = []
    for item in issues:
        keys = item.get("cards") or ([item["shot"]] if item.get("shot") else [])
        fields = item.get("fields") or ([item["field"]] if item.get("field") else [])
        positions = {(key, item.get("index"), field) for key in keys or [None] for field in fields}
        if item.get("owner", "writer") != "writer" or item.get("status") == "pending":
            positions = set()
        rows.append((item, positions))
    return rows


def _check_row(record, prior, *, sent, summary):
    stage = record.get("phase")
    technical = stage in ("executor", "ingest")
    problems = record["problems"]
    if not isinstance(problems, list) or not all(isinstance(x, str) for x in problems):
        raise ValueError("检查记录不完整")
    decision = record.get("decision", {})
    check = record.get("assetCheck") or {}
    if not isinstance(check, dict) or not isinstance(decision, dict):
        raise ValueError("检查记录不完整")
    verified = not problems and stage == "precheck" and "run" in record
    row = dict(attempt=record["attempt"], count=len(problems), passed=verified, sent=sent,
               phase=stage if stage in ("precheck", "schema", "ingest", "executor") else "legacy")
    if check:
        row.update(received=check["received"], checked=check["checked"], waitingCount=len(check["waiting"]))
        if "expected" in check:
            row.update(expected=len(check["expected"]), missingCount=len(check["missing"]))
    if decision and "run" in record:
        row.update(used=decision["used"], limit=decision["limit"], remaining=decision["remaining"],
                   allowed=decision.get("allowed", False))
    if summary:
        return row
    if decision:
        row.update(reason=decision.get("reason"), progress=decision.get("progress"))
    if stage == "schema":
        row["problems"] = [dict(message="回稿格式未能完整读取，内容仍待核对。", owner="role", status="unverified")]
        return row
    if technical:
        row["problems"] = [dict(message="执行或入库未完成，请核对原回执。", owner="system", status="unverified")]
        return row
    from collections import defaultdict, deque
    from .executors.cli import redact
    same = (prior.get("run") and prior["run"] == record.get("run") and prior.get("input") == record.get("input"))
    previous, current = _details(prior) if same else [], _details(record)
    prior_positions = {p for _, positions in previous for p in positions}
    current_positions = {p for _, positions in current for p in positions}
    old_check = prior.get("assetCheck") or {}
    comparable = (check and old_check.get("correction") and check["received"] == check["checked"]
                  and check["checked"] >= old_check["received"]
                  and not any(i["owner"] != "writer" for i in check["issues"]))
    row["resolved"] = []
    for item, positions in previous:
        if not positions or positions & current_positions:
            continue
        if verified or comparable or all(f"{k}.{f}" in record.get("fixed", ()) for k, _, f in positions):
            label = "、".join(str(k) for k in item.get("cards", []) if k)
            message = item["message"]
            if label and label not in message:
                message = label + " · " + message
            row["resolved"].append(redact(message, len(message)))
    row["waiting"] = check.get("waiting", [])
    row["problems"] = []
    # Preserve occurrence order for older saved records that contain extra text-only problems.
    by_message = defaultdict(deque)
    for item, positions in current:
        by_message[item["message"]].append((item, positions))
    for message in problems:
        item, positions = by_message[message].popleft() if by_message[message] else ({}, set())
        status = "reported"
        if item.get("status") == "pending" or item.get("owner") in ("system", "external"):
            status = "unverified"
        elif same and positions:
            status = "pending" if positions & prior_positions else "new"
        row["problems"].append(dict(message=redact(message, len(message)), owner=item.get("owner", "role"),
                                    cards=item.get("cards", []), status=status))
    return row


def report(directory, run, dispatches, *, summary=False):
    """On-demand only. Never return an executor payload, raw responses, or manuscript data in the activity summary."""
    groups, incomplete = [], False
    paths = [directory]
    for prefix in ("segment-", "plan-batch-", "plan-patch-", "review-scene-"):
        paths.extend(sorted(p for p in directory.glob(prefix+"*") if p.is_dir() and not p.is_symlink()))
    for folder in paths:
        unit = "" if folder == directory else folder.name
        rows, prior, label = [], {}, ""
        files = [folder / f"validation-attempt-{i}.json" for i in (1, 2, 3)]
        if unit:
            files.append(folder / "validation-complete.json")
        for path in files:
            if not path.is_file() or path.is_symlink():
                continue
            try:
                item = json.loads(path.read_bytes())
                number = item["attempt"]
                if (type(number) is not int or number not in (1, 2, 3)
                        or item.get("run", run["id"]) != run["id"]
                        or item.get("input", run["input_hash"]) != run["input_hash"]
                        or (path.name != "validation-complete.json" and path.name != f"validation-attempt-{number}.json")
                        or (prior and (prior.get("segment"), prior.get("basis")) !=
                            (item.get("segment"), item.get("basis")))):
                    raise ValueError("检查记录不匹配")
                row = _check_row(item, prior, sent=(unit, number + 1) in dispatches, summary=summary)
                rows.append(row)
                label = item.get("segment", "")
                prior = item
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                incomplete = True
                prior = {}
        if rows:
            groups.append(dict(label="" if summary else label, rows=rows))
    return dict(groups=groups, incomplete=incomplete)
