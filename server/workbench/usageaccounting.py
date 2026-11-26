"""Read-only usage normalization, deduplicated receipt accounting, and local input material breakdown."""
from __future__ import annotations

import json
from pathlib import Path


def _int_or_none(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def normalize_usage(receipt: dict) -> dict:
    """Normalize provider usage receipts without double-counting cached input or reasoning output.

    Conventions:
    - cached_input_tokens is a subset of input_tokens (never added on top of input_tokens).
    - reasoning_tokens is a subset of output_tokens (never added on top of output_tokens).
    - Missing usage is marked known=False (never coerced to zero).
    """
    usage = receipt.get("usage") if isinstance(receipt, dict) else None
    if not isinstance(usage, dict):
        return dict(
            known=False,
            inputTokens=None,
            cachedInputTokens=None,
            outputTokens=None,
            reasoningTokens=None,
            totalTokens=None,
        )

    inp = _int_or_none(usage.get("prompt_tokens"))
    if inp is None:
        inp = _int_or_none(usage.get("input_tokens"))
    out = _int_or_none(usage.get("completion_tokens"))
    if out is None:
        out = _int_or_none(usage.get("output_tokens"))

    if inp is None or out is None:
        return dict(
            known=False,
            inputTokens=inp,
            cachedInputTokens=None,
            outputTokens=out,
            reasoningTokens=None,
            totalTokens=None,
        )

    p_details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    c_details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    cached = _int_or_none(p_details.get("cached_tokens")) if isinstance(p_details, dict) else None
    reasoning = _int_or_none(c_details.get("reasoning_tokens")) if isinstance(c_details, dict) else None

    return dict(
        known=True,
        inputTokens=inp,
        cachedInputTokens=cached,
        outputTokens=out,
        reasoningTokens=reasoning,
        totalTokens=inp + out,
    )


def receipt_identity(receipt: dict, fallback_key: str = "") -> str:
    """Stable identity for one submitted model request so polls/recoveries never double-count."""
    if not isinstance(receipt, dict):
        return fallback_key
    for field in ("clientRequestId", "responseId", "requestId"):
        val = receipt.get(field)
        if isinstance(val, str) and val.strip():
            return f"{field}:{val.strip()}"
    return fallback_key


def classify_event(receipt: dict) -> str:
    """Distinguish newly submitted requests, retries/repairs, and non-billable query/recovery events."""
    action = str(receipt.get("eventType") or receipt.get("policy") or "").strip().lower()
    if action in ("poll", "query", "recovery", "ingest", "cache_hit"):
        return "query_or_recovery"
    if action in ("explicit_resubmission", "retry", "format_repair") or (
        isinstance(receipt.get("attempt"), int) and receipt["attempt"] > 1 and receipt.get("previous")
    ):
        return "retry_or_repair"
    return "new_submission"


def dedupe_receipts(receipts: list[dict]) -> list[dict]:
    """Deduplicate receipts by request identity, merging usage brought back by query/recovery events."""
    by_id: dict[str, dict] = {}
    order: list[str] = []
    pending_updates: dict[str, list[dict]] = {}

    def _merge_usage_into(base: dict, extra: dict) -> dict:
        if normalize_usage(base)["known"]:
            return base
        if not normalize_usage(extra)["known"]:
            return base
        merged = dict(base, usage=extra["usage"])
        for field in ("reportedModel", "state", "responseId", "requestId"):
            if not merged.get(field) and extra.get(field):
                merged[field] = extra[field]
        return merged

    for idx, rec in enumerate(receipts):
        if not isinstance(rec, dict):
            continue
        ident = receipt_identity(rec, fallback_key=f"anon:{idx}")
        if classify_event(rec) == "query_or_recovery":
            if ident in by_id:
                by_id[ident] = _merge_usage_into(by_id[ident], rec)
            else:
                pending_updates.setdefault(ident, []).append(rec)
            continue
        if ident not in by_id:
            merged = rec
            for extra in pending_updates.pop(ident, ()):
                merged = _merge_usage_into(merged, extra)
            by_id[ident] = merged
            order.append(ident)
            continue
        by_id[ident] = _merge_usage_into(by_id[ident], rec)
    return [by_id[k] for k in order]


def summarize_receipts(receipts: list[dict]) -> dict:
    """Aggregate known totals and explicit gaps across deduplicated model receipts."""
    unique = dedupe_receipts(receipts)
    totals = dict(
        requests=len(unique),
        knownRequests=0,
        unknownRequests=0,
        inputTokens=0,
        cachedInputTokens=0,
        outputTokens=0,
        reasoningTokens=0,
        totalTokens=0,
    )
    gaps: list[dict] = []
    by_purpose: dict[str, dict] = {}

    for rec in unique:
        norm = normalize_usage(rec)
        purpose = str(rec.get("purpose") or "unknown")
        bucket = by_purpose.setdefault(
            purpose,
            dict(requests=0, knownRequests=0, unknownRequests=0, inputTokens=0, outputTokens=0, totalTokens=0),
        )
        bucket["requests"] += 1
        if not norm["known"]:
            totals["unknownRequests"] += 1
            bucket["unknownRequests"] += 1
            gaps.append(
                dict(
                    identity=receipt_identity(rec),
                    purpose=purpose,
                    state=rec.get("state"),
                    model=rec.get("reportedModel") or rec.get("model"),
                    reason="missing_usage",
                )
            )
            continue
        totals["knownRequests"] += 1
        totals["inputTokens"] += norm["inputTokens"]
        totals["cachedInputTokens"] += norm["cachedInputTokens"] or 0
        totals["outputTokens"] += norm["outputTokens"]
        totals["reasoningTokens"] += norm["reasoningTokens"] or 0
        totals["totalTokens"] += norm["totalTokens"]
        bucket["knownRequests"] += 1
        bucket["inputTokens"] += norm["inputTokens"]
        bucket["outputTokens"] += norm["outputTokens"]
        bucket["totalTokens"] += norm["totalTokens"]

    return dict(
        knownTotals=totals,
        gaps=gaps,
        byPurpose=by_purpose,
    )


def load_directory_receipts(directory: Path) -> list[dict]:
    """Load all api-dispatch-*.json receipts under a directory."""
    result: list[dict] = []
    if not directory.is_dir():
        return result
    for path in sorted(directory.rglob("api-dispatch-*.json")):
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            data = dict(data, _path=str(path))
            result.append(data)
    return result


def _material_category(role: str) -> str:
    r = (role or "").lower()
    if any(k in r for k in ("method", "skill", "contract", "guide", "rule", "instruction")):
        return "methods_and_rules"
    if any(k in r for k in ("adopted", "script", "story", "character", "world", "treatment", "kickoff", "settings")):
        return "upstream_context"
    if any(k in r for k in ("history", "review", "issue", "repair", "decision", "supplement", "note")):
        return "history_and_notes"
    if any(k in r for k in ("image", "ref", "observation", "palette", "catalog", "asset")):
        return "references_and_images"
    if any(k in r for k in ("base", "draft", "segment", "manuscript", "plan", "prompt")):
        return "current_manuscript"
    return "other"


def _estimate_tokens(text: str) -> int:
    """Rough local token estimate (~1.5 chars/token for mixed CJK/ASCII); never a provider billing figure."""
    if not text:
        return 0
    return max(1, round(len(text) / 1.5))


def input_material_breakdown(entries: list[dict]) -> dict:
    """Compute local byte/estimated-token composition for 08/09 inputs.

    Explicitly marked as local estimates so they are never confused with provider-reported Tokens.
    """
    categories: dict[str, dict] = {}
    total_bytes = 0
    total_est = 0
    image_count = 0

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        role = str(entry.get("role") or "other")
        cat = _material_category(role)
        bucket = categories.setdefault(cat, dict(items=0, bytes=0, estimatedTokens=0))
        bucket["items"] += 1
        if "data" in entry:
            image_count += 1
            raw = entry["data"]
            size = len(raw) if isinstance(raw, (bytes, bytearray)) else len(str(raw).encode("utf-8"))
            bucket["bytes"] += size
            total_bytes += size
        else:
            text = str(entry.get("text") or "")
            size = len(text.encode("utf-8"))
            est = _estimate_tokens(text)
            bucket["bytes"] += size
            bucket["estimatedTokens"] += est
            total_bytes += size
            total_est += est

    return dict(
        isLocalEstimate=True,
        note="本地材料字节与粗估 Token，仅供构成拆账，不等同于供应商实际回执 Token",
        totalBytes=total_bytes,
        totalEstimatedTokens=total_est,
        imageAttachments=image_count,
        categories=categories,
    )


def record_dispatch_breakdown(
    directory: Path,
    label: str,
    entries: list[dict],
    *,
    prompt: str | None = None,
    images: list | tuple = (),
    is_format_repair: bool = False,
) -> dict:
    """Persist per-dispatch local material breakdown for 08 batch / 09 segment / format-repair calls."""
    from .storage import canonical, write_atomic

    breakdown = input_material_breakdown(entries)
    breakdown["label"] = label
    breakdown["isFormatRepair"] = bool(is_format_repair)
    if isinstance(prompt, str):
        breakdown["actualPromptBytes"] = len(prompt.encode("utf-8"))
        breakdown["actualPromptEstimatedTokens"] = _estimate_tokens(prompt)
    if images:
        breakdown["actualImageCount"] = len(images)
    safe_label = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(label))[:80] or "call"
    directory.mkdir(parents=True, exist_ok=True)
    write_atomic(directory / f"input-breakdown-{safe_label}.json", canonical(breakdown))
    return breakdown
