"""PreToolUse impulse gate and fail-closed pre-PR gate checks."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._context import (
    _SCRIPTS_DIR,
    _extract_command_text,
    _extract_written_text,
    _hook_envelope,
    _is_command_tool,
)
from ._responses import _advisory_response
from .lease_escalation import _deny_with_lease_escalation


_IMPULSE_EDIT_TOOLS: frozenset[str] = frozenset({
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "apply_patch",
})


_IMPULSE_GH_PR_CREATE_RE = re.compile(r"\bgh\s+pr\s+create\b", re.IGNORECASE)


_IMPULSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("time.sleep()", re.compile(r"\btime\.sleep\s*\(")),
    ("asyncio.sleep()", re.compile(r"\basyncio\.sleep\s*\(")),
    ("retry logic", re.compile(r"\b(?:retry_count|max_retries)\b|@retry\b")),
    ("fallback", re.compile(r"fallback", re.IGNORECASE)),
    ("workaround", re.compile(r"workaround", re.IGNORECASE)),
    ("band-aid", re.compile(r"band[-_\s]?aid", re.IGNORECASE)),
    ("feature flag disabled", re.compile(r"FEATURE_FLAG[^\n]*False")),
    ("enabled=False", re.compile(r"enabled\s*=\s*False\b")),
    ("broad exception swallow", re.compile(r"except\s+Exception\s*:\s*pass\b")),
)


_IMPULSE_STATE: dict[str, dict[str, int]] = {}


def reset_impulse_gate_state(session_id: str | None = None) -> None:
    """Clear in-memory impulse-gate escalation counts (all sessions or one session)."""
    if session_id is None:
        _IMPULSE_STATE.clear()
    else:
        _IMPULSE_STATE.pop(str(session_id), None)


def _format_impulse_gate(reason: str, *, escalation_level: str = "whisper", count: int = 1) -> str:
    """Format helpful-peer coaching message for whisper -> yell -> block escalation."""
    next_action = (
        "Run the failing command or read the exact primary source, fix the root cause, "
        "and verify with a targeted test instead of adding a workaround."
    )
    if escalation_level == "block":
        return (
            f"[IMPULSE-GATE — CURE THE SOURCE] [BLOCK ({count}x)] Trigger: {reason}\n"
            f"1) Original end-user outcome? Failure family: band-aid/silent-swallow masking real defects.\n"
            f"2) Why it matters: repeated stubs hide upstream failures and compound rework.\n"
            f"3) Does this diff cure the source or mask it? Next action: {next_action}"
        )
    if escalation_level == "yell":
        return (
            f"[IMPULSE-GATE — CURE THE SOURCE] [YELL ({count}x)] Trigger: {reason}\n"
            f"1) Original end-user outcome? Failure family: band-aid/workaround instead of root cure.\n"
            f"2) Why it matters: a third hit triggers a hard block.\n"
            f"3) Does this diff cure the source or mask it? Next action: {next_action}"
        )
    return (
        f"[IMPULSE-GATE — CURE THE SOURCE] [WHISPER ({count}x)] Trigger: {reason}\n"
        f"1) Original end-user outcome? Prevents band-aid/silent-failure regressions.\n"
        f"2) Why it matters: fix the upstream cause or confirm why this is intentional.\n"
        f"3) Does this diff cure the source or mask it? Next action: {next_action}"
    )


def _record_impulse_hit(session_id: str, signature: str, state_path: Path | None = None) -> tuple[int, str]:
    """Increment per-session/per-signature impulse counter and return (count, escalation_level)."""
    sid = str(session_id or "default")
    sig = str(signature or "unknown")
    bucket: dict[str, int]
    if state_path is not None:
        data: dict[str, dict[str, int]] = {}
        try:
            if state_path.is_file():
                loaded = json.loads(state_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    data = loaded
        except Exception:
            data = {}
        bucket = dict(data.get(sid) or {})
        count = int(bucket.get(sig) or 0) + 1
        bucket[sig] = count
        data[sid] = bucket
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass
    else:
        bucket = _IMPULSE_STATE.setdefault(sid, {})
        count = int(bucket.get(sig) or 0) + 1
        bucket[sig] = count

    if count >= 3:
        return count, "block"
    if count == 2:
        return count, "yell"
    return count, "whisper"


def impulse_gate_decision(
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate stateful whisper -> yell -> block impulse gate for a tool call."""
    if not isinstance(tool_input, dict):
        return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}
    norm = str(tool_name or "").strip()
    matched_reason = ""
    if _is_command_tool(norm):
        cmd_text = _extract_command_text(tool_input)
        if cmd_text and _IMPULSE_GH_PR_CREATE_RE.search(cmd_text):
            matched_reason = "gh pr create"
    elif norm in _IMPULSE_EDIT_TOOLS:
        written = _extract_written_text(norm, tool_input)
        if written:
            for label, pat in _IMPULSE_PATTERNS:
                if pat.search(written):
                    matched_reason = label
                    break
    if not matched_reason:
        return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}

    sid = session_id if session_id is not None else "default"
    count, esc_level = _record_impulse_hit(sid, matched_reason, state_path=state_path)
    msg = _format_impulse_gate(matched_reason, escalation_level=esc_level, count=count)
    return {
        "level": esc_level,
        "signature": matched_reason,
        "count": count,
        "message": msg,
        "block": esc_level == "block",
    }


def _run_fail_closed_pre_pr_gate(ws_root: Path | None) -> str | None:
    """Fast diff-scoped fail-closed pre-PR gate for ``gh pr create``.

    Returns a HARD BLOCK message if changed files fail ``anti_theater_guard`` or
    ``check_public_hygiene``. Returns ``None`` when ``ws_root`` is not a git repo,
    has no changed files, or passes all diff-scoped checks (letting execution
    continue to ``evaluate_impulse_gate``).
    """
    if ws_root is None:
        return None
    root = Path(ws_root)
    if not (root / ".git").exists():
        return None

    import subprocess

    changed: set[str] = set()
    for git_args in (
        ("git", "diff", "--name-only"),
        ("git", "diff", "--cached", "--name-only"),
        ("git", "diff", "--name-only", "origin/main...HEAD"),
    ):
        try:
            proc = subprocess.run(
                list(git_args),
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except Exception:
            return None
        if proc.returncode == 0 and proc.stdout:
            for line in proc.stdout.splitlines():
                rel = line.strip().replace("\\", "/")
                if rel and (root / rel).is_file():
                    changed.add(rel)

    if not changed:
        return None

    failures: list[str] = []
    plugin_root = Path(__file__).resolve().parent.parent.parent

    # 1. Diff-scoped anti_theater_guard (including --tdd-slop-guard for test files)
    changed_py = sorted(p for p in changed if p.endswith(".py"))
    atg_script = root / "scripts" / "anti_theater_guard.py"
    if not atg_script.is_file():
        atg_script = plugin_root / "scripts" / "anti_theater_guard.py"
    if changed_py and atg_script.is_file():
        atg_cmd = [
            sys.executable,
            "-I",
            "-B",
            str(atg_script),
            "--repo-root",
            str(root),
            "--strict",
            "--format",
            "json",
        ]
        try:
            proc = subprocess.run(
                atg_cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stdout or proc.stderr or "").strip()[:500]
                failures.append(f"anti_theater_guard (exit {proc.returncode}): {detail}")
        except Exception:
            pass

    # 2. Diff-scoped public hygiene check
    hygiene_script = root / "scripts" / "check_public_hygiene.py"
    if not hygiene_script.is_file():
        hygiene_script = plugin_root / "scripts" / "check_public_hygiene.py"
    if hygiene_script.is_file():
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(hygiene_script), "--repo", str(root)],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stdout or proc.stderr or "").strip()[:500]
                failures.append(f"check_public_hygiene (exit {proc.returncode}): {detail}")
        except Exception:
            pass

    if not failures:
        return None
    joined = " | ".join(failures)
    return (
        f"[PRE-PR GATE — HARD BLOCK] Diff-scoped pre-PR checks failed before `gh pr create`: "
        f"{joined}. Fix the violations above and re-run."
    )


def evaluate_impulse_gate(
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
) -> str:
    """Return stateful whisper -> yell -> block coaching message when an impulse pattern fires."""
    decision = impulse_gate_decision(
        tool_name,
        tool_input,
        session_id=session_id,
        state_path=state_path,
    )
    return str(decision.get("message") or "")


@register_guard(priority=55, phases=("PreToolUse",))
def check_pre_pr_gate(ctx: GuardContext) -> dict[str, Any] | None:
    if ctx.is_cmd and _IMPULSE_GH_PR_CREATE_RE.search(ctx.cmd_text):
        pre_pr_block = _run_fail_closed_pre_pr_gate(ctx.ws_root)
        if pre_pr_block:
            return _deny_with_lease_escalation(
                pre_pr_block,
                ctx.harness,
                ws_root=ctx.ws_root,
                payload=ctx.payload,
                level=ctx.level,
                active_leases=ctx.active_leases,
                lease_error=ctx.lease_error,
            )
    return None


@register_guard(priority=80, phases=("PreToolUse",))
def check_impulse_gate(ctx: GuardContext) -> dict[str, Any] | None:
    impulse_msg = evaluate_impulse_gate(ctx.tool_name or "", ctx.args)
    if impulse_msg:
        return _advisory_response(
            impulse_msg,
            ctx.harness,
            event_type=_hook_envelope.EventType.PRE_TOOL_USE,
        )
    return None
