"""Deterministic short-code mapping for image/material version IDs.

Enforces three hard boundaries:
1. Codes bind to concrete version IDs and are frozen in the request payload (never re-sorted on recovery).
2. Single-image omission is allowed only when there is a single target and no alternative candidate selection.
3. Legacy responses/caches using raw 36-char versionIds remain readable without re-dispatching completed runs.
"""
from __future__ import annotations


def build_map(ids: list[str], prefix: str = "I") -> tuple[dict[str, str], dict[str, str]]:
    """Build deterministic short-code <-> real-ID bijections preserving input order."""
    code_to_id: dict[str, str] = {}
    id_to_code: dict[str, str] = {}
    for raw in ids:
        if not isinstance(raw, str) or not raw or raw in id_to_code:
            continue
        code = f"{prefix}{len(code_to_id) + 1}"
        code_to_id[code] = raw
        id_to_code[raw] = code
    return code_to_id, id_to_code


def resolve_id(value, code_to_id: dict[str, str], valid_ids: set[str] | None = None) -> str | None:
    """Resolve either a short code or a legacy raw ID to the concrete version ID."""
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not token:
        return None
    if token in code_to_id:
        return code_to_id[token]
    allowed = valid_ids if valid_ids is not None else set(code_to_id.values())
    if token in allowed:
        return token
    return None


def single_target_omittable(target_ids: list[str], candidate_ids: list[str] | None = None) -> bool:
    """True only when there is exactly one target and no multi-candidate replacement choice."""
    unique_targets = list(dict.fromkeys(t for t in target_ids if isinstance(t, str) and t))
    if len(unique_targets) != 1:
        return False
    if candidate_ids is None:
        return True
    unique_cands = {c for c in candidate_ids if isinstance(c, str) and c}
    return unique_cands <= set(unique_targets)
