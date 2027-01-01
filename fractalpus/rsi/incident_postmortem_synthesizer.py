"""Deterministic production failure receipt -> Bucket-A scrubbed postmortem draft synthesizer."""

# wiring-exempt: reason=disjoint Wave-9 EU-2 lane (#8848) under Epic #8846; live RSI CLI/hook integration tracked in follow-up wiring slice expiry=2027-02-01

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

__all__ = [
    "IncidentReceipt",
    "MastClassification",
    "PostmortemDraft",
    "assert_bucket_a_clean",
    "classify_mast_mode",
    "parse_receipt",
    "render_living_issue_markdown",
    "scrub_public_text",
    "synthesize_postmortem",
    "synthesize_postmortem_draft",
]

_WINDOWS_PATH_RE = re.compile(r"""[A-Za-z]:[\\/][^\s"'<>|]+""")
_POSIX_HOME_RE = re.compile(r"""(?:/home|/Users)/[^/\s"'<>|]+(?:/[^\s"'<>|]*)?""")
_TOKEN_PREFIXES = (
    "gh" + "p_",
    "gh" + "o_",
    "gh" + "u_",
    "gh" + "s_",
    "gh" + "r_",
    "github" + "_pat_",
    "sk" + "-",
    "AI" + "za",
)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(prefix) for prefix in _TOKEN_PREFIXES) + r")[A-Za-z0-9_\-]{8,}\b"
)
_BEARER_RE = re.compile(r"""(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{6,}""")
_KV_SECRET_RE = re.compile(
    r"""(?i)\b(token|api_key|secret|password|passwd|authorization)\s*([:=])\s*(?!<REDACTED>)([^\s,;'"`]+)"""
)

_MAST_RULES: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
    (
        "MAST-VERIFY",
        "verify",
        "Verification / Termination",
        "Matched verification, assertion, or termination failure indicators.",
        ("assert", "verify", "validation", "timeout", "hang", "loop", "termination", "mismatch", "check"),
    ),
    (
        "MAST-COORD",
        "coord",
        "Alignment / Coordination",
        "Matched coordination, handoff, lock, or concurrency failure indicators.",
        ("deadlock", "race", "lock", "handoff", "coord", "dispatch", "queue", "sync", "conflict", "stale"),
    ),
    (
        "MAST-ENV",
        "env",
        "Tool / Environment",
        "Matched runtime environment, filesystem, network, or permission failure indicators.",
        ("permission", "errno", "oserror", "ioerror", "filenotfound", "network", "connection", "socket", "env", "path", "429"),
    ),
    (
        "MAST-SPEC",
        "spec",
        "Specification / Design",
        "Matched schema, contract, type, or specification failure indicators.",
        ("schema", "contract", "spec", "valueerror", "typeerror", "keyerror", "attributeerror", "invalid", "missing", "parse"),
    ),
)


@dataclass(frozen=True)
class IncidentReceipt:
    """Validated structured production failure receipt."""

    component: str
    error_class: str
    file_line: str
    occurrences: int
    utc: str
    message: str = ""
    detail: str = ""
    context: str = ""
    before_behavior: str = ""
    after_behavior: str = ""
    expiry_days: int = 14


@dataclass(frozen=True)
class MastClassification:
    """Deterministic MAST failure-mode classification."""

    tag: str
    category: str
    label: str
    rationale: str


@dataclass(frozen=True)
class PostmortemDraft:
    """Bucket-A scrubbed, MAST-tagged living-issue markdown patch draft."""

    mast_tag: str
    mast_category: str
    reason: str
    expiry_utc: str
    utc: str
    before: str
    after: str
    occurrences: int
    component: str
    error_class: str
    file_line: str
    markdown: str
    fingerprint: str


def _require_non_empty_str(raw: Mapping[str, Any], field: str) -> str:
    if field not in raw:
        raise ValueError(f"Missing required field: {field}")
    value = raw[field]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Field '{field}' must be a non-empty string")
    return value.strip()


def _optional_str(raw: Mapping[str, Any], field: str) -> str:
    if field not in raw or raw[field] is None:
        return ""
    value = raw[field]
    if not isinstance(value, str):
        raise ValueError(f"Field '{field}' must be a string")  # noqa: TRY004
    return value.strip()


def _require_positive_int(raw: Mapping[str, Any], field: str, *, default: int | None = None) -> int:
    if field not in raw:
        if default is not None:
            return default
        raise ValueError(f"Missing required field: {field}")
    value = raw[field]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"Field '{field}' must be an integer >= 1")
    return value


def _parse_utc_timestamp(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Field 'utc' must be a non-empty ISO-8601 UTC timestamp string")
    text = value.strip()
    if not text.endswith(("Z", "+00:00")):
        raise ValueError("Field 'utc' must end with 'Z' or '+00:00'")
    iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError as exc:
        raise ValueError(f"Field 'utc' is not a valid ISO-8601 timestamp: {text}") from exc
    if parsed.tzinfo is None:
        raise ValueError("Field 'utc' must include UTC timezone info")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_receipt(raw: Mapping[str, Any]) -> IncidentReceipt:
    """Validate and normalize a raw receipt mapping into an IncidentReceipt."""
    if not isinstance(raw, Mapping):
        raise ValueError("Receipt payload must be a mapping")  # noqa: TRY004
    component = _require_non_empty_str(raw, "component")
    error_class = _require_non_empty_str(raw, "error_class")
    file_line = _require_non_empty_str(raw, "file_line")
    occurrences = _require_positive_int(raw, "occurrences")
    if "utc" not in raw:
        raise ValueError("Missing required field: utc")
    utc = _parse_utc_timestamp(raw["utc"])
    expiry_days = _require_positive_int(raw, "expiry_days", default=14)
    return IncidentReceipt(
        component=component,
        error_class=error_class,
        file_line=file_line,
        occurrences=occurrences,
        utc=utc,
        message=_optional_str(raw, "message"),
        detail=_optional_str(raw, "detail"),
        context=_optional_str(raw, "context"),
        before_behavior=_optional_str(raw, "before_behavior"),
        after_behavior=_optional_str(raw, "after_behavior"),
        expiry_days=expiry_days,
    )


def classify_mast_mode(receipt: IncidentReceipt) -> MastClassification:
    """Deterministically classify an IncidentReceipt into a MAST failure mode."""
    haystack = (
        f"{receipt.error_class} {receipt.component} "
        f"{receipt.message} {receipt.detail} {receipt.context}"
    ).lower()
    for tag, category, label, rationale, keywords in _MAST_RULES:
        for keyword in keywords:
            if keyword in haystack:
                return MastClassification(
                    tag=tag,
                    category=category,
                    label=label,
                    rationale=f"{rationale} (keyword: '{keyword}')",
                )
    return MastClassification(
        tag="MAST-SPEC",
        category="spec",
        label="Specification / Design",
        rationale="Default deterministic fallback: no specific keyword rule matched.",
    )


def scrub_public_text(text: str) -> str:
    """Redact host paths and secret/token patterns for Bucket-A public safety."""
    scrubbed = _WINDOWS_PATH_RE.sub("<HOST_PATH>", text)
    scrubbed = _POSIX_HOME_RE.sub("<HOME_PATH>", scrubbed)
    scrubbed = _BEARER_RE.sub("Bearer <REDACTED>", scrubbed)
    scrubbed = _SECRET_TOKEN_RE.sub("<REDACTED>", scrubbed)
    scrubbed = _KV_SECRET_RE.sub(r"\1\2<REDACTED>", scrubbed)
    return scrubbed


def assert_bucket_a_clean(text: str) -> None:
    """Fail closed if any host path or secret/token pattern survives in text."""
    checks: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("Windows host path", _WINDOWS_PATH_RE),
        ("POSIX home path", _POSIX_HOME_RE),
        ("Secret token", _SECRET_TOKEN_RE),
        ("Bearer token", _BEARER_RE),
        ("Key-value secret", _KV_SECRET_RE),
    )
    for label, pattern in checks:
        if pattern.search(text):
            raise ValueError(f"Bucket-A hygiene violation detected: {label}")


def render_living_issue_markdown(draft_fields: Mapping[str, Any]) -> str:
    """Render a living-issue markdown patch draft from scrubbed draft fields."""
    lines = [
        f"### [{draft_fields['mast_tag']}] {draft_fields['component']} — {draft_fields['error_class']}",
        "",
        f"- **Timestamp (UTC):** {draft_fields['utc']}",
        f"- **MAST Tag:** {draft_fields['mast_tag']} ({draft_fields['mast_category']})",
        f"- **Reason:** {draft_fields['reason']}",
        f"- **Expiry:** {draft_fields['expiry_utc']}",
        f"- **Before -> After:** {draft_fields['before']} -> {draft_fields['after']}",
        f"- **Location:** `{draft_fields['file_line']}`",
        f"- **Occurrences:** {draft_fields['occurrences']}",
    ]
    detail = str(draft_fields.get("detail", "")).strip()
    context = str(draft_fields.get("context", "")).strip()
    if detail or context:
        lines.extend(["", "#### Detail / Context"])
        if detail:
            lines.append(f"- **Detail:** {detail}")
        if context:
            lines.append(f"- **Context:** {context}")
    return "\n".join(lines) + "\n"


def synthesize_postmortem_draft(receipt: IncidentReceipt) -> PostmortemDraft:
    """Synthesize a Bucket-A scrubbed, MAST-tagged PostmortemDraft from a receipt."""
    classification = classify_mast_mode(receipt)
    component = scrub_public_text(receipt.component)
    error_class = scrub_public_text(receipt.error_class)
    file_line = scrub_public_text(receipt.file_line)
    detail = scrub_public_text(receipt.detail)
    context = scrub_public_text(receipt.context)

    before = (
        scrub_public_text(receipt.before_behavior)
        if receipt.before_behavior
        else f"Unhandled {error_class} triggered in {component}"
    )
    after = (
        scrub_public_text(receipt.after_behavior)
        if receipt.after_behavior
        else f"Fail-closed guard prevents {error_class} recurrence in {component}"
    )

    utc_dt = datetime.fromisoformat(receipt.utc[:-1] + "+00:00").astimezone(timezone.utc)
    expiry_utc = (utc_dt + timedelta(days=receipt.expiry_days)).isoformat().replace("+00:00", "Z")
    reason = scrub_public_text(
        f"{error_class} in {component} observed {receipt.occurrences} time(s); {classification.rationale}"
    )

    canonical = {
        "component": component,
        "error_class": error_class,
        "file_line": file_line,
        "occurrences": receipt.occurrences,
        "utc": receipt.utc,
        "mast_tag": classification.tag,
        "mast_category": classification.category,
        "reason": reason,
        "expiry_utc": expiry_utc,
        "before": before,
        "after": after,
        "detail": detail,
        "context": context,
    }
    fingerprint = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    markdown = render_living_issue_markdown(canonical)
    assert_bucket_a_clean(markdown)

    return PostmortemDraft(
        mast_tag=classification.tag,
        mast_category=classification.category,
        reason=reason,
        expiry_utc=expiry_utc,
        utc=receipt.utc,
        before=before,
        after=after,
        occurrences=receipt.occurrences,
        component=component,
        error_class=error_class,
        file_line=file_line,
        markdown=markdown,
        fingerprint=fingerprint,
    )


def synthesize_postmortem(raw: Mapping[str, Any]) -> PostmortemDraft:
    """Convenience wrapper: parse a raw receipt mapping and synthesize a PostmortemDraft."""
    return synthesize_postmortem_draft(parse_receipt(raw))
