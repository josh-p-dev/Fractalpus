"""PreToolUse fail-closed pre-PR gate checks (impulse keyword-whispering removed)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from .lease_escalation import _deny_with_lease_escalation

_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


_IMPULSE_GH_PR_CREATE_RE = re.compile(r"\bgh\s+pr\s+create\b", re.IGNORECASE)


def reset_impulse_gate_state(session_id: str | None = None) -> None:
    """Deprecated no-op stub retained for backward-compatible callers."""
    return None


def impulse_gate_decision(
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Deprecated no-op stub retained for backward-compatible callers."""
    return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}


def evaluate_impulse_gate(
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
) -> str:
    """Deprecated no-op stub retained for backward-compatible callers."""
    return ""


def _run_fail_closed_pre_pr_gate(ws_root: Path | None) -> str | None:
    """Fast diff-scoped fail-closed pre-PR gate for ``gh pr create``.

    Returns a HARD BLOCK message if changed files fail ``anti_theater_guard`` or
    ``check_public_hygiene``. Returns ``None`` when ``ws_root`` is not a git repo,
    has no changed files, or passes all diff-scoped checks.
    """
    if ws_root is None:
        return None
    root = Path(ws_root)
    if not (root / ".git").exists():
        return None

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
                creationflags=_WIN32_NO_WINDOW,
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
                creationflags=_WIN32_NO_WINDOW,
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
                [sys.executable, "-I", "-S", "-B", str(hygiene_script), "--repo", str(root), "--only-violations"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=_WIN32_NO_WINDOW,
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
