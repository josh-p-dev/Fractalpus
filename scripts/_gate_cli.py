#!/usr/bin/env python3
"""Shared pure-stdlib argparse helpers for Fractalpus quality-gate scripts.

Provides unified CLI conventions across gate scripts (for example
``scripts/anti_theater_guard.py``, ``scripts/anti_app_overfit_gate.py``, and
``scripts/no_cul_gate.py``):

- Repo root selection: ``--repo-root`` / ``--repo`` (canonical ``repo_root`` dest)
- Output formatting: ``--format {text,json}`` and ``--json`` shorthand
- Incremental diff scoping: ``--changed-files``, ``--git-diff``, ``--base``
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any


def _windows_silent_subprocess_kwargs() -> dict[str, Any]:
    """Return pure-stdlib subprocess kwargs that suppress console popups on Windows."""
    if sys.platform != "win32":
        return {}
    kwargs: dict[str, Any] = {
        "creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
    }
    if hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
        si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["startupinfo"] = si
    return kwargs


def add_repo_root_args(
    parser: argparse.ArgumentParser,
    *,
    default: str = ".",
) -> argparse.ArgumentParser:
    """Register ``--repo-root`` and its ``--repo`` alias on ``parser``."""
    parser.add_argument(
        "--repo-root",
        "--repo",
        dest="repo_root",
        default=default,
        help="Repository root to scan.",
    )
    return parser


def add_output_format_args(
    parser: argparse.ArgumentParser,
    *,
    default: str = "text",
) -> argparse.ArgumentParser:
    """Register ``--format {json,text}`` and ``--json`` shorthand on ``parser``."""
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default=default,
        help="Output format.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Shortcut for --format json.",
    )
    return parser


def resolve_output_format(args: argparse.Namespace) -> str:
    """Return ``'json'`` when ``--json`` or ``--format json`` was supplied, else ``'text'``."""
    if getattr(args, "json_output", False):
        return "json"
    fmt = getattr(args, "format", "text")
    return "json" if fmt == "json" else "text"


def add_incremental_diff_args(
    parser: argparse.ArgumentParser,
    *,
    default_base: str | None = None,
) -> argparse.ArgumentParser:
    """Register ``--changed-files``, ``--git-diff``, and ``--base`` on ``parser``."""
    parser.add_argument(
        "--changed-files",
        nargs="*",
        action="extend",
        default=None,
        help="Incremental list of changed file paths to scan.",
    )
    parser.add_argument(
        "--git-diff",
        action="store_true",
        help="Scan files changed vs --base (plus staged and untracked).",
    )
    parser.add_argument(
        "--base",
        default=default_base,
        help="Git ref for --git-diff (defaults to origin/main when omitted).",
    )
    return parser


def add_common_gate_args(
    parser: argparse.ArgumentParser,
    *,
    default_repo_root: str = ".",
    default_format: str = "text",
    default_base: str | None = None,
) -> argparse.ArgumentParser:
    """Register repo-root, output-format, and incremental-diff flags together."""
    add_repo_root_args(parser, default=default_repo_root)
    add_output_format_args(parser, default=default_format)
    add_incremental_diff_args(parser, default_base=default_base)
    return parser


def _is_skipped_worktree_path(rel_path: str) -> bool:
    """Return True if path lives inside a nested ``.ops/worktrees/`` checkout."""
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.startswith(".ops/worktrees/") or "/.ops/worktrees/" in norm


def resolve_changed_files(
    repo_root: Path | str,
    *,
    changed_files: Sequence[str] | None = None,
    git_diff: bool = False,
    base: str | None = None,
    extensions: tuple[str, ...] | None = None,
) -> list[str]:
    """Resolve deduplicated changed file paths from explicit list and/or ``git diff``.

    When ``git_diff`` is True and ``base`` is empty/None, defaults to ``origin/main``
    and safely skips failing git refs (e.g. single-commit repos without ``origin/main``).
    """
    root = Path(repo_root)
    found: set[str] = set()

    if changed_files:
        for raw in changed_files:
            rel = str(raw).strip().replace("\\", "/")
            if rel and not _is_skipped_worktree_path(rel):
                found.add(rel)

    if git_diff:
        effective_base = (base or "").strip() or "origin/main"
        commands = (
            ["git", "diff", "--name-only", "--diff-filter=ACMR", f"{effective_base}...HEAD"],
            ["git", "diff", "--name-only", "--diff-filter=ACMR", effective_base],
            ["git", "diff", "--name-only", "--cached", "--diff-filter=ACMR"],
            ["git", "ls-files", "--others", "--exclude-standard"],
        )
        for cmd in commands:
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    check=False,
                    **_windows_silent_subprocess_kwargs(),
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode != 0:
                continue
            for raw in proc.stdout.splitlines():
                rel = raw.strip().replace("\\", "/")
                if not rel or _is_skipped_worktree_path(rel):
                    continue
                if extensions and not any(rel.endswith(ext) for ext in extensions):
                    continue
                if (root / rel).is_file():
                    found.add(rel)

    return sorted(found)
