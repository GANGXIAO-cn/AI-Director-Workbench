"""Executor interface: probe / start / cancel. The service validates every result."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class ExecRequest:
    run_id: str
    purpose: str            # create | revise | review
    kind: str               # contract branch: draft | review
    prompt: str             # full text, passed via stdin; built only from the input manifest
    schema: Optional[dict]  # vendor-shaped single branch; None for direct manuscript replies
    session_mode: str       # "new" (creation, may be resumed later) | "ephemeral" (review)
    workdir: Path           # empty per-run directory
    model: Optional[str] = None
    effort: Optional[str] = None
    timeout: int = 300
    images: list = field(default_factory=list)   # local files the reviewer must look at, in order
    connection: dict = field(default_factory=dict)
    attempt: int = 1        # initial request or the single format retry
    independent_review: bool = False  # scoped review using the discussion reply format
    product_query: Optional[dict] = None  # official lookup only
    videos: list = field(default_factory=list)
    follow_background_receipt: bool = False  # unattended visual analysis can keep querying an accepted response

    reply_format: str = "legacy-v1"  # frozen with the dispatch, never inferred from schema=None
    audio_url: Optional[str] = field(default=None, repr=False)  # inline audio, never written to receipts


@dataclass
class ExecOutcome:
    ok: bool
    structured: Optional[dict] = None
    session_id: Optional[str] = None
    reported_model: Optional[str] = None
    reported_effort: Optional[str] = None
    error_class: Optional[str] = None   # quota | authentication | timeout | network | schema | unknown
    diagnostic: str = ""
    quota_resets_at: Optional[str] = None
    events: list = field(default_factory=list)
    executable: Optional[str] = None
    version: Optional[str] = None
    isolation: dict = field(default_factory=dict)
    usage: Optional[dict] = None

    text: Optional[str] = None


FIELD_FORMAT = "fields-v2"
TEXT_FORMATS = ("text-v2", "segment-v2", FIELD_FORMAT)


def text_result(text, **metadata):
    """Only called after the provider has confirmed the final assistant message."""
    if not isinstance(text, str) or not text.strip():
        return ExecOutcome(False, error_class="empty_response", diagnostic="未收到完整正文", **metadata)
    from .cli import antigravity_quota_notice
    if antigravity_quota_notice(text):
        return ExecOutcome(False, error_class="quota", diagnostic="服务商额度已用完", **metadata)
    if text.strip().lower() in {"unauthorized", "invalid api key", "authentication required", "not logged in"}:
        return ExecOutcome(False, error_class="authentication", diagnostic="服务商要求重新认证", **metadata)
    return ExecOutcome(True, text=text, **metadata)


class Executor:
    name = "base"

    def probe(self) -> dict:
        raise NotImplementedError

    def start(self, request: ExecRequest) -> ExecOutcome:
        raise NotImplementedError

    def cancel(self, run_id: str) -> bool:
        return False


def supports_images(executor, model):
    check = getattr(executor, "supports_images", None)
    return check(model) if check else getattr(executor, "reads_images", False)


def film_input_mode(executor, model):
    return "all-frames" if supports_images(executor, model) else None
