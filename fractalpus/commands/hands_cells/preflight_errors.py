"""Actionable pre-flight error classifier and formatter for Ghost Hands CLI.

Produces crisp, structured recovery hints (``remediation_hint`` in ``--json``
mode and clean human-readable output on stderr) with non-zero exit codes and
zero raw Python tracebacks.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PreflightErrorInfo:
    """Structured classification for a Ghost Hands pre-flight or CLI error."""

    code: str
    category: str
    message: str
    remediation_hint: str
    exit_code: int = 1


_RULES: tuple[tuple[tuple[str, ...], str, str, str, int], ...] = (
    (
        ("kill_switch_engaged", "kill-switch", "kill switch", "killswitcherror"),
        "kill_switch_engaged",
        "policy_blocked",
        (
            "Clear the kill switch with `fractalpus hands kill-switch clear` "
            "and unset FRACTALPUS_GHOST_HANDS_KILL_SWITCH before retrying."
        ),
        2,
    ),
    (
        ("foreground_copilot_not_armed", "foreground_copilot_expired", "foreground_copilot_focus_lost"),
        "foreground_copilot_unarmed",
        "policy_blocked",
        (
            "Re-run with --arm-foreground (optional --arm-foreground-ttl 30) "
            "to arm a short-TTL foreground_copilot session; it auto-disarms on TTL expiry or focus loss."
        ),
        2,
    ),
    (
        (
            "permissionerror",
            "permission_denied",
            "permission denied",
            "access is denied",
            "accessibility permission",
            "screen recording",
            "input monitoring",
            "missing permission",
            "not authorized",
            "eacces",
            "eperm",
            "uac",
        ),
        "permission_denied",
        "missing_permissions",
        (
            "Grant desktop Accessibility, Screen Recording, and Input Monitoring permissions "
            "(or run from an elevated/interactive desktop session) and re-run `fractalpus hands status`."
        ),
        2,
    ),
    (
        (
            "display_unavailable",
            "no display",
            "cannot open display",
            "display not found",
            "wayland_display",
            "monitor not found",
            "no monitor",
            "headless session",
            "desktop session unavailable",
            "winstation",
            "dxgi",
        ),
        "display_unavailable",
        "unavailable_display",
        (
            "Ensure an active graphical desktop/display session is attached "
            "(set DISPLAY or WAYLAND_DISPLAY on Linux, or sign in to an interactive desktop session) "
            "and verify with `fractalpus hands topology`."
        ),
        2,
    ),
    (
        ("target_not_allowlisted",),
        "target_not_allowlisted",
        "missing_target",
        (
            "Add the target window handle or process to `ghost_hands.hwnd_allowlist` "
            "in `.ops/fractalpus.json` (or pass `--owned-window-demo` for self-test) and check `fractalpus hands auth`."
        ),
        2,
    ),
    (
        (
            "target_not_found",
            "window not found",
            "window_not_found",
            "hwnd not found",
            "no matching window",
            "missing target",
            "no such window",
            "target window",
        ),
        "target_not_found",
        "missing_target",
        (
            "Verify the target application is open and visible using `fractalpus hands windows` "
            "or pass a valid `--hwnd` handle / `--app` name."
        ),
        2,
    ),
    (
        ("gh_cli_not_found", "ghost-hands-cli binary not found", "binary not found"),
        "gh_cli_not_found",
        "missing_binary",
        (
            "Build or install `ghost-hands-cli` (for example: "
            "`cargo build --manifest-path crates/fractalpus-ghost-hands/Cargo.toml "
            "--release --features windows_live --bin ghost-hands-cli`) "
            "or set FRACTALPUS_GHOST_HANDS_CLI_BIN to its path."
        ),
        2,
    ),
    (
        ("tier_not_allowed",),
        "tier_not_allowed",
        "policy_blocked",
        (
            "Check `ghost_hands.allowed_tiers` in `.ops/fractalpus.json` via `fractalpus hands auth` "
            "and invoke from an authorized tier."
        ),
        2,
    ),
    (
        ("ghost_hands_disabled",),
        "ghost_hands_disabled",
        "policy_blocked",
        (
            "Enable Ghost Hands by setting `ghost_hands.enabled` to `true` in `.ops/fractalpus.json` "
            "and confirm with `fractalpus hands auth`."
        ),
        2,
    ),
    (
        ("gh_cli_timeout", "timed out", "timeout"),
        "gh_cli_timeout",
        "execution_timeout",
        (
            "Inspect system load and responsive target window state via `fractalpus hands status`, "
            "then retry the command."
        ),
        2,
    ),
    (
        ("gh_cli_invalid_json",),
        "gh_cli_invalid_json",
        "protocol_error",
        (
            "Check `ghost-hands-cli` compatibility and stderr output, then verify health with "
            "`fractalpus hands status --json`."
        ),
        2,
    ),
)

_DEFAULT_REMEDIATION = (
    "Run `fractalpus hands status` to inspect desktop, display, binary, and policy readiness, "
    "then retry with corrected flags."
)


def _strip_traceback_text(raw: str) -> str:
    """Ensure no multi-line Python traceback leaks into CLI error messages."""
    text = str(raw or "").strip()
    if not text:
        return "Ghost Hands command failed."
    if "Traceback (most recent call last):" in text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return lines[-1] if lines else "Ghost Hands command failed."
    first_line = text.splitlines()[0].strip()
    return first_line or "Ghost Hands command failed."


def classify_preflight_error(
    error_or_reason: str | BaseException,
    *,
    command: str = "",
    code: str | None = None,
) -> PreflightErrorInfo:
    """Classify an exception or error reason into an actionable pre-flight hint."""
    if isinstance(error_or_reason, BaseException):
        exc_name = error_or_reason.__class__.__name__
        raw_msg = _strip_traceback_text(str(error_or_reason) or exc_name)
        explicit_code = code or getattr(error_or_reason, "code", None)
        if isinstance(error_or_reason, PermissionError):
            haystack = f"permissionerror {exc_name} {raw_msg} {explicit_code or ''}".lower()
        else:
            haystack = f"{exc_name} {raw_msg} {explicit_code or ''}".lower()
    else:
        raw_msg = _strip_traceback_text(error_or_reason)
        explicit_code = code
        haystack = f"{raw_msg} {explicit_code or ''}".lower()

    for keywords, rule_code, category, hint, exit_code in _RULES:
        if any(kw in haystack for kw in keywords):
            return PreflightErrorInfo(
                code=str(explicit_code or rule_code),
                category=category,
                message=raw_msg,
                remediation_hint=hint,
                exit_code=exit_code,
            )

    fallback_code = str(explicit_code or (f"{command}_error" if command else "ghost_hands_error"))
    return PreflightErrorInfo(
        code=fallback_code,
        category="preflight_error",
        message=raw_msg,
        remediation_hint=_DEFAULT_REMEDIATION,
        exit_code=1,
    )


def format_preflight_error_payload(
    command: str,
    error_or_reason: str | BaseException,
    *,
    code: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured JSON error payload with ``remediation_hint`` and no traceback."""
    info = classify_preflight_error(error_or_reason, command=command, code=code)
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "error": info.message,
        "error_code": info.code,
        "category": info.category,
        "remediation_hint": info.remediation_hint,
    }
    if isinstance(error_or_reason, BaseException):
        payload["error_type"] = error_or_reason.__class__.__name__
    if code is not None:
        payload["code"] = code
    elif info.code:
        payload["code"] = info.code
    if extra:
        for k, v in extra.items():
            if k not in payload:
                payload[k] = v
    return payload


def format_preflight_error_human(
    command: str,
    error_or_reason: str | BaseException,
    *,
    code: str | None = None,
) -> str:
    """Build a crisp human-readable error message with an actionable remediation line."""
    info = classify_preflight_error(error_or_reason, command=command, code=code)
    return (
        f"error ({command}): [{info.code}] {info.message}\n"
        f"remediation: {info.remediation_hint}"
    )


def emit_preflight_error(
    command: str,
    error_or_reason: str | BaseException,
    *,
    as_json: bool,
    code: str | None = None,
    exit_code: int | None = None,
    extra: dict[str, Any] | None = None,
) -> int:
    """Emit structured JSON (stdout) or human-readable hint (stderr); return non-zero code."""
    info = classify_preflight_error(error_or_reason, command=command, code=code)
    effective_rc = int(exit_code) if exit_code is not None else info.exit_code
    if effective_rc == 0:
        effective_rc = 1
    if as_json:
        payload = format_preflight_error_payload(command, error_or_reason, code=code, extra=extra)
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        sys.stderr.write(format_preflight_error_human(command, error_or_reason, code=code) + "\n")
    return effective_rc


def enrich_receipt_with_remediation(
    receipt: dict[str, Any],
    *,
    command: str = "",
) -> dict[str, Any]:
    """Attach ``remediation_hint`` to failure receipts without clobbering existing fields."""
    if not isinstance(receipt, dict):
        return receipt
    is_failure = receipt.get("ok") is False or bool(receipt.get("error"))
    if not is_failure:
        return receipt
    out = dict(receipt)
    reason_or_err = str(out.get("reason") or out.get("error") or out.get("error_code") or "")
    if not reason_or_err:
        return out
    info = classify_preflight_error(reason_or_err, command=command or str(out.get("command") or ""))
    out.setdefault("remediation_hint", info.remediation_hint)
    out.setdefault("error_category", info.category)
    return out
