#!/usr/bin/env python3
"""Anti-Flattening CI Gate & Razor-Thin L0 Shell-Ops Redirect Gate.

Pure Python 3.10+ stdlib gate enforcing two invariants:
  1. No SmartScript flattening phrasing (e.g. ``SmartScripts ($0)``,
     ``$0 SmartScript``, ``$0_share``) in role definitions or tracked docs.
     SmartScripts must be described as 3-Gear SmartScripts
     (S0 + S1 Jev 1.16.0 + S2 DeepSeek V4.1-1214:floor + Programmatic
     Subscription Harness).
  2. Razor-Thin L0 Shell-Ops Redirect Gate: detects multi-statement shell
     inspection/ops commands hand-rolled at L0 and redirects to
     ``chief_of_staff`` delegation or composable 3-gear SmartScripts
     (``depot://meta/do`` / ``depot://meta/smartscript-composer``).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

FLATTENING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("smartscripts_paren_zero_dollar", re.compile(r"SmartScripts\s*\(\s*\$0\s*\)", re.IGNORECASE)),
    ("zero_dollar_smartscript", re.compile(r"`?\$0`?\s+SmartScript", re.IGNORECASE)),
    ("zero_dollar_share_label", re.compile(r"\$0_share", re.IGNORECASE)),
)

EXCLUDED_REL_PATHS: frozenset[str] = frozenset(
    {
        "scripts/anti_smartscript_flattening_gate.py",
        "tests/test_ww3_anti_flattening_and_razor_thin_l0_gate.py",
    }
)

_SCAN_GLOBS: tuple[str, ...] = (
    "pcp/roles/*.md",
    "fractalpus/rsi/wave_scorecard.py",
)

_SHELL_SEPARATOR_RE = re.compile(r"\s*(?:;|&&|\|\|)\s*")
_REDIRECT_TARGETS: tuple[str, ...] = (
    "chief_of_staff",
    "depot://meta/do",
    "depot://meta/smartscript-composer",
)
_OPS_TOKEN_RE = re.compile(
    r"\b(?:gh|git|pytest|ruff|python3?|pip|Select-String|Get-ChildItem|Get-Content|grep|find|ls|cat|awk|sed)\b",
    re.IGNORECASE,
)


def _normalize_rel_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _candidate_files(root: Path, base: str | None = None) -> list[Path]:
    if base:
        try:
            proc = subprocess.run(
                ["git", "diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                files: list[Path] = []
                for line in proc.stdout.splitlines():
                    rel = line.strip().replace("\\", "/")
                    if not rel or rel in EXCLUDED_REL_PATHS:
                        continue
                    cand = root / rel
                    if cand.is_file() and (
                        rel.startswith("pcp/roles/") and rel.endswith(".md")
                        or rel == "fractalpus/rsi/wave_scorecard.py"
                    ):
                        files.append(cand)
                return sorted(set(files))
        except (OSError, subprocess.SubprocessError):
            pass

    collected: set[Path] = set()
    for pattern in _SCAN_GLOBS:
        for match in root.glob(pattern):
            if match.is_file():
                rel = _normalize_rel_path(match, root)
                if rel not in EXCLUDED_REL_PATHS:
                    collected.add(match)
    return sorted(collected)


def scan_flattening(
    root: str | Path = ".",
    *,
    base: str | None = None,
) -> list[dict[str, Any]]:
    """Scan scoped files for SmartScript flattening phrasing."""
    root_path = Path(root)
    violations: list[dict[str, Any]] = []
    for path in _candidate_files(root_path, base=base):
        rel = _normalize_rel_path(path, root_path)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for rule_id, pattern in FLATTENING_PATTERNS:
                if pattern.search(line):
                    violations.append(
                        {
                            "file": rel,
                            "line": lineno,
                            "rule": rule_id,
                            "snippet": line.strip(),
                            "message": (
                                "Replace flattening phrasing with 3-Gear SmartScripts "
                                "(S0 + S1 Jev 1.16.0 + S2 DeepSeek V4.1-1214:floor + "
                                "Programmatic Subscription Harness)."
                            ),
                        }
                    )
    return violations


def check_l0_shell_ops(command: str) -> dict[str, Any]:
    """Detect hand-rolled multi-statement L0 shell inspection/ops commands."""
    raw = str(command or "").strip()
    if not raw:
        return {
            "redirect_required": False,
            "reason": "empty_command",
            "statement_count": 0,
            "redirect_targets": [],
        }
    statements = [s.strip() for s in _SHELL_SEPARATOR_RE.split(raw) if s.strip()]
    line_count = len([ln for ln in raw.splitlines() if ln.strip()])
    effective_statements = max(len(statements), line_count)
    ops_hits = _OPS_TOKEN_RE.findall(raw)
    redirect_required = effective_statements >= 2 and len(ops_hits) >= 2
    if not redirect_required:
        return {
            "redirect_required": False,
            "reason": "single_or_non_ops_command",
            "statement_count": effective_statements,
            "redirect_targets": [],
        }
    return {
        "redirect_required": True,
        "reason": "multi_statement_l0_shell_ops",
        "statement_count": effective_statements,
        "redirect_targets": list(_REDIRECT_TARGETS),
        "message": (
            "Razor-Thin L0 Redirect: delegate multi-statement shell ops to "
            "chief_of_staff or composable 3-gear SmartScripts "
            "(depot://meta/do / depot://meta/smartscript-composer)."
        ),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anti_smartscript_flattening_gate",
        description="Enforce 3-Gear SmartScript terminology and Razor-Thin L0 shell-ops redirects.",
    )
    parser.add_argument("--root", default=".", help="Repository root directory.")
    parser.add_argument("--base", default=None, help="Optional git base ref for diff scanning.")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero on violations.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument(
        "--check-l0-shell",
        default=None,
        help="Check a shell command string for Razor-Thin L0 multi-statement ops redirect.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.check_l0_shell is not None:
        result = check_l0_shell_ops(args.check_l0_shell)
        if args.json:
            sys.stdout.write(json.dumps(result, indent=2) + "\n")
        elif result["redirect_required"]:
            sys.stdout.write(result["message"] + "\n")
        else:
            sys.stdout.write("OK: no L0 redirect required\n")
        return 1 if result["redirect_required"] else 0

    violations = scan_flattening(args.root, base=args.base)
    payload = {
        "ok": len(violations) == 0,
        "violation_count": len(violations),
        "violations": violations,
    }
    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    elif violations:
        for item in violations:
            sys.stdout.write(
                f"{item['file']}:{item['line']}: [{item['rule']}] {item['message']}\n"
            )
    else:
        sys.stdout.write("OK: anti_smartscript_flattening_gate clean (0 violations)\n")
    if violations and (args.strict or not args.json):
        return 1
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
