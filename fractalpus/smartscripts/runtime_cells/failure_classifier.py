"""Failure classification, health-state constants, and no-op step detection."""

from __future__ import annotations

import ast
import math
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus.smartscripts.compiler import SmartScriptStep
from fractalpus.smartscripts.healer import _health_lock, _health_snapshot

QUARANTINE_FAILURE_THRESHOLD = 3
DEFAULT_DEGRADE_AFTER = 3
STRUCTURAL_DEGRADE_THRESHOLD = 3
TRANSIENT_DEGRADE_THRESHOLD = 5
COOLING_DURATION_SECONDS = 300.0
HALF_OPEN_PROBE_AFTER_SECONDS = 1800.0

FAILURE_CLASS_TRANSIENT = "TRANSIENT"
FAILURE_CLASS_POST_COMMIT_NONFATAL = "POST_COMMIT_NONFATAL"
FAILURE_CLASS_STRUCTURAL_DRIFT = "STRUCTURAL_DRIFT"
FAILURE_CLASS_EXECUTION = "EXECUTION_FAILURE"

_RUNNABLE_HEALTH_STATES: frozenset[str] = frozenset({"healthy", "degraded", "cooling"})
_TRANSIENT_EXIT_CODES: frozenset[int] = frozenset({124, 137})
_TRANSIENT_MARKERS: tuple[str, ...] = (
    "timeoutexpired",
    "timed out",
    "command timed out",
    "http 429",
    "http 502",
    "http 503",
    "status 429",
    "status 502",
    "status 503",
    "status code 429",
    "status code 502",
    "status code 503",
    "429 too many requests",
    "502 bad gateway",
    "503 service unavailable",
    "winerror 32",
    "being used by another process",
    "temporarily unavailable",
    "econnreset",
    "connection reset",
    "rate limit",
)
_POST_COMMIT_NONFATAL_MARKERS: tuple[str, ...] = (
    "cannot delete branch",
    "used by worktree",
    "checked out at",
    "already merged",
    "was already merged",
)
_STRUCTURAL_DRIFT_MARKERS: tuple[str, ...] = (
    "unrecognized arguments",
    "usage:",
    "no such option",
    "unknown flag",
    "unknown option",
    "ambiguous option",
    "the following arguments are required",
    "invalid choice",
    "command not found",
    "not found in registry",
    "is not recognized as an internal or external command",
    "unsupported step_kind",
    "assertion failed",
)
_TRIVIAL_NOOP_COMMANDS = frozenset({"echo", "true", "pass", ":", "nop", "noop"})


def _has_non_skipped_live_step(step_outputs: Sequence[Any]) -> bool:
    """Return True iff at least one step output executed (non-skipped) and succeeded."""
    return any(
        isinstance(entry, dict)
        and not entry.get("skipped", False)
        and bool(entry.get("succeeded", False))
        for entry in step_outputs
    )


def _is_noop_command(argv: Sequence[str]) -> bool:
    """Recognize inert commands underneath common launchers without executing source."""
    if not argv:
        return True
    cmd = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    if cmd in _TRIVIAL_NOOP_COMMANDS:
        return True
    args = argv[1:]
    if re.fullmatch(r"py(?:thonw?)?(?:\d+(?:\.\d+)*)?", cmd):
        for i, arg in enumerate(args):
            if arg.startswith("-c"):
                code = arg[2:] or (args[i + 1] if i + 1 < len(args) else "")
                try:
                    body = ast.parse(code).body
                except (SyntaxError, ValueError, RecursionError):
                    return False
                return all(
                    isinstance(stmt, ast.Pass)
                    or isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                    for stmt in body
                )
            if not arg.startswith("-") or arg == "-m":
                break
        return False
    for i, arg in enumerate(args):
        if cmd == "cmd" and arg.lower() == "/c":
            code = " ".join(args[i + 1:]).strip().removeprefix("@")
        elif cmd in {"sh", "bash", "dash", "zsh", "ksh"} and re.fullmatch("-[a-zA-Z]*c", arg):
            code = args[i + 1] if i + 1 < len(args) else ""
        elif cmd in {"pwsh", "powershell"} and arg.lower() in {"-c", "-command"}:
            code = " ".join(args[i + 1:])
        else:
            continue
        # A pipeline or compound command may do work beyond the initial echo.
        code = code.strip().rstrip(";")
        if re.search(r"[;&|<>\n]", code):
            return False
        try:
            return _is_noop_command(shlex.split(code, comments=cmd != "cmd"))
        except ValueError:
            return False
    return False


def _is_trivial_noop_step(step: SmartScriptStep, params: dict[str, Any]) -> bool:
    if step.step_kind == "assertion":
        return params.get("condition") is None
    if step.step_kind in {"shell", "python_callable"}:
        action = step.action or params.get("callable_name", "")
        if str(action).strip().lower() in _TRIVIAL_NOOP_COMMANDS:
            return True
    if step.step_kind == "shell":
        raw_argv = params.get("argv")
        return _is_noop_command(raw_argv if isinstance(raw_argv, (list, tuple)) else ())
    return False


def _has_live_work(step_outputs: Sequence[dict[str, Any]]) -> bool:
    # A zero baseline is valid. Only successful nontrivial work gets this key.
    return any("baseline_tokens" in entry for entry in step_outputs)


def _parse_utc_iso(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_half_open_probe_due(
    health: Mapping[str, Any],
    *,
    now_utc: datetime | None = None,
    probe_after_seconds: float = HALF_OPEN_PROBE_AFTER_SECONDS,
) -> bool:
    """Return True when a degraded skill has waited >= 30 min for half-open auto-recovery."""
    state = str(health.get("health_state") or "").strip().lower()
    if state != "degraded" and not health.get("degraded"):
        return False
    if state in ("retired", "quarantined") or health.get("retired") or health.get("quarantined"):
        return False
    anchor = _parse_utc_iso(health.get("last_probe_utc")) or _parse_utc_iso(
        health.get("last_failure_utc")
    )
    if anchor is None:
        return False
    current = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    return (current - anchor).total_seconds() >= max(0.0, float(probe_after_seconds))


def classify_execution_failure(
    *,
    exit_code: int | None = None,
    error_message: str = "",
    stderr: str = "",
    stdout: str = "",
    outputs: Mapping[str, Any] | None = None,
    step_kind: str = "",
    skill_id: str = "",
    failed_step_index: int | None = None,
    commit_point_index: int | None = None,
) -> str:
    """Classify a step failure BEFORE mutating ``health.json``.

    Returns one of ``POST_COMMIT_NONFATAL``, ``TRANSIENT``, ``STRUCTURAL_DRIFT``,
    or ``EXECUTION_FAILURE``.
    """
    out_map = outputs if isinstance(outputs, Mapping) else {}
    out_err = str(out_map.get("error") or "")
    out_stderr = str(out_map.get("stderr") or "")
    combined_err = f"{error_message}\n{stderr}\n{out_err}\n{out_stderr}".lower()
    combined_all = f"{combined_err}\n{stdout}".lower()

    is_strictly_post_commit = (
        failed_step_index is not None
        and commit_point_index is not None
        and failed_step_index > commit_point_index
    )
    has_commit_evidence = (
        out_map.get("post_commit_nonfatal") is True
        or out_map.get("already_merged") is True
    )
    if is_strictly_post_commit and has_commit_evidence:
        if out_map.get("post_commit_nonfatal") is True or any(
            m in combined_all for m in _POST_COMMIT_NONFATAL_MARKERS
        ):
            return FAILURE_CLASS_POST_COMMIT_NONFATAL

    if exit_code in _TRANSIENT_EXIT_CODES or any(m in combined_all for m in _TRANSIENT_MARKERS):
        return FAILURE_CLASS_TRANSIENT

    if (
        exit_code in {2, 127}
        or step_kind == "assertion"
        or any(m in combined_err for m in _STRUCTURAL_DRIFT_MARKERS)
    ):
        return FAILURE_CLASS_STRUCTURAL_DRIFT

    return FAILURE_CLASS_EXECUTION


def _is_valid_measured_benefit(raw: Any) -> bool:
    if not isinstance(raw, Mapping) or not raw:
        return False
    for val in raw.values():
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return False
        if not math.isfinite(float(val)) or float(val) <= 0.0:
            return False
    return True


def _dispatch_state(skill_dir: Path, version: int | None) -> tuple[str, dict[str, Any]]:
    try:
        with _health_lock(skill_dir):
            state, health, _ = _health_snapshot(skill_dir, version)
    except OSError:
        return "unavailable", {}
    return state, health
