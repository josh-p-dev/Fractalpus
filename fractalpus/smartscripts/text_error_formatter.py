"""Text-mode failure formatter for SmartScript execution receipts.
# cli-only-intentional: reason=text-mode CLI stderr error formatter wired into smartscripts_cmd.py expiry=2027-06-30

Formats failed SmartScript run payloads for human-readable stderr output:
- Extracts ``error_details.message`` (falling back to ``error`` / ``fallback_reason``).
- Extracts the failing step ID/name when present.
- Appends a bounded, secret-redacted stderr tail without dumping multi-MB logs.
- Tolerates missing, ``None``, or malformed fields without raising ``AttributeError``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_DEFAULT_STDERR_TAIL_BYTES = 2048
_DEFAULT_MESSAGE_BYTES = 1024

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (
        re.compile(
            r"(?i)((?:api[_-]?key|secret|token|password|passwd)\s*[:=]\s*['\"]?)([^\s'\",;]{6,})"
        ),
        r"\1[REDACTED]",
    ),
)


def _redact_secrets(text: str) -> str:
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def _truncate_utf8_tail(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8", errors="replace")
    if max_bytes <= 0:
        return "", bool(encoded)
    if len(encoded) <= max_bytes:
        return text, False
    tail = encoded[-max_bytes:]
    # Decode safely from the first valid UTF-8 character boundary.
    return tail.decode("utf-8", errors="ignore"), True


def _truncate_utf8_head(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if max_bytes <= 0:
        return ""
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore") + "... [truncated]"


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return str(value).strip()


def _extract_failing_step(payload: Mapping[str, Any], error_details: Mapping[str, Any]) -> str:
    for source in (error_details, payload):
        sid = _safe_str(source.get("step_id") or source.get("stage_id"))
        sname = _safe_str(source.get("step_name") or source.get("stage_name"))
        if sid and sname and sid != sname:
            return f"{sid} ({sname})"
        if sid:
            return sid
        if sname:
            return sname
        for key in ("failing_step", "failed_step", "stage"):
            val = source.get(key)
            if isinstance(val, Mapping):
                vs_id = _safe_str(val.get("id") or val.get("step_id") or val.get("name"))
                vs_name = _safe_str(val.get("name") or val.get("step_name"))
                if vs_id and vs_name and vs_id != vs_name:
                    return f"{vs_id} ({vs_name})"
                if vs_id:
                    return vs_id
                if vs_name:
                    return vs_name
            elif val:
                return _safe_str(val)

    # Check step/stage result lists for the first failed entry.
    for list_key in ("steps", "step_results", "stages", "stage_results"):
        items = payload.get(list_key)
        if not isinstance(items, (list, tuple)):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            item_ok = item.get("ok")
            item_success = item.get("success")
            status = _safe_str(item.get("status")).lower()
            if item_ok is False or item_success is False or status in {"failed", "error", "timeout"}:
                sid = _safe_str(item.get("id") or item.get("step_id") or item.get("stage_id"))
                sname = _safe_str(item.get("name") or item.get("step_name"))
                if sid and sname and sid != sname:
                    return f"{sid} ({sname})"
                if sid:
                    return sid
                if sname:
                    return sname
    return ""


def _extract_stderr(payload: Mapping[str, Any], error_details: Mapping[str, Any]) -> str:
    for source in (error_details, payload):
        for key in ("stderr_tail", "stderr"):
            raw = source.get(key)
            text = _safe_str(raw)
            if text:
                return text

    for list_key in ("steps", "step_results", "stages", "stage_results"):
        items = payload.get(list_key)
        if not isinstance(items, (list, tuple)):
            continue
        for item in reversed(items):
            if not isinstance(item, Mapping):
                continue
            item_ok = item.get("ok")
            item_success = item.get("success")
            status = _safe_str(item.get("status")).lower()
            if item_ok is False or item_success is False or status in {"failed", "error", "timeout"}:
                text = _safe_str(item.get("stderr_tail") or item.get("stderr"))
                if text:
                    return text
    return ""


def format_smartscript_failure_text(
    result: Any,
    *,
    stderr_tail_bytes: int = _DEFAULT_STDERR_TAIL_BYTES,
    message_bytes: int = _DEFAULT_MESSAGE_BYTES,
) -> str:
    """Format a failed SmartScript execution result for text-mode stderr output.

    Always returns a bounded, secret-redacted multi-line string without raising
    on missing, ``None``, or non-mapping payloads.
    """
    if not isinstance(result, Mapping):
        raw_text = _redact_secrets(_safe_str(result)) or "unknown SmartScript failure"
        return f"SmartScript failure: {_truncate_utf8_head(raw_text, message_bytes)}"

    raw_details = result.get("error_details")
    error_details: Mapping[str, Any] = raw_details if isinstance(raw_details, Mapping) else {}

    skill_id = _safe_str(result.get("skill_id") or result.get("id"))
    err_type = _safe_str(error_details.get("error_type") or result.get("error_type"))
    message = _safe_str(
        error_details.get("message")
        or result.get("error")
        or result.get("message")
        or result.get("fallback_reason")
    )
    fallback_reason = _safe_str(result.get("fallback_reason"))
    failing_step = _extract_failing_step(result, error_details)
    stderr_text = _extract_stderr(result, error_details)

    header_parts = ["SmartScript failure"]
    if skill_id:
        header_parts.append(f"skill={skill_id}")
    if failing_step:
        header_parts.append(f"step={failing_step}")
    if err_type:
        header_parts.append(f"type={err_type}")
    lines = [" ".join(header_parts)]

    if message:
        safe_msg = _truncate_utf8_head(_redact_secrets(message), message_bytes)
        lines.append(f"  message: {safe_msg}")
    else:
        lines.append("  message: (none provided)")

    if fallback_reason and fallback_reason != message:
        safe_reason = _truncate_utf8_head(_redact_secrets(fallback_reason), message_bytes)
        lines.append(f"  fallback_reason: {safe_reason}")

    if stderr_text:
        redacted_stderr = _redact_secrets(stderr_text)
        bounded_stderr, truncated = _truncate_utf8_tail(redacted_stderr, stderr_tail_bytes)
        prefix = f"  stderr (last {stderr_tail_bytes} bytes, truncated):" if truncated else "  stderr:"
        lines.append(prefix)
        for sline in bounded_stderr.splitlines():
            lines.append(f"    {sline}")

    return "\n".join(lines)
