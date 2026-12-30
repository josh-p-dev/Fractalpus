#!/usr/bin/env python3
"""Permanent CI anti-drift gate banning legacy CUL naming regressions.

Zero allowlist exceptions. Scans ``fractalpus/``,
``crates/fractalpus-ghost-hands/``, and ``tests/`` for legacy ``CUL``
identifiers in both relative paths and text file contents.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

SCAN_DIRS: tuple[str, ...] = (
    "fractalpus",
    "crates/fractalpus-ghost-hands",
    "tests",
)

SKIP_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        "target",
        ".git",
        "node_modules",
        ".pytest_cache",
    }
)

# Compiled patterns for legacy CUL naming regressions.
# Boundaries ensure normal English words (e.g. calculate, particular, circular,
# molecular, articulate, faculty, difficulty, curriculum, sculpt, occlude,
# specular, masculine, spectacular, secular, culture, cultivate, inculcate,
# ridiculous, meticulous, miraculous, binocular, vascular, muscular,
# vernacular, oracular) do not false-positive.
CASE_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bCUL\b"),
    re.compile(r"\bcul\b"),
    re.compile(r"\bCul\b"),
    re.compile(r"(?<![A-Za-z])cul(?=_)"),
    re.compile(r"(?<=_)cul(?![A-Za-z])"),
    re.compile(r"(?<![A-Za-z])CUL(?=[A-Z_0-9]|$)"),
    re.compile(r"(?<![A-Za-z])Cul(?=[A-Z])"),
)

CASE_INSENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bculd\b", re.IGNORECASE),
    re.compile(r"\bCulError\b", re.IGNORECASE),
    re.compile(r"\bcul_cli_path\b", re.IGNORECASE),
    re.compile(r"\bcul_cli\b", re.IGNORECASE),
    re.compile(r"fractalpus\.cul\b", re.IGNORECASE),
    re.compile(r"FRACTALPUS_CUL", re.IGNORECASE),
    re.compile(r"cul_kill_switch", re.IGNORECASE),
    re.compile(r"cul_outcomes", re.IGNORECASE),
    re.compile(r"_cul_", re.IGNORECASE),
)

ALL_PATTERNS: tuple[re.Pattern[str], ...] = (
    *CASE_SENSITIVE_PATTERNS,
    *CASE_INSENSITIVE_PATTERNS,
)

RULE_PATH = "legacy_cul_path"
RULE_NAME = "legacy_cul_name"
BINARY_PROBE_BYTES = 8192


def _find_match(text: str) -> str | None:
    """Return the first legacy CUL match in ``text``, or ``None``."""
    for pattern in ALL_PATTERNS:
        match = pattern.search(text)
        if match is not None:
            return match.group(0)
    return None


def _is_binary_bytes(sample: bytes) -> bool:
    """Return True if ``sample`` appears to be binary data."""
    return b"\x00" in sample


def _read_text_file(path: Path) -> str | None:
    """Read a UTF-8 text file, returning ``None`` for binary/unreadable files."""
    try:
        with path.open("rb") as fh:
            probe = fh.read(BINARY_PROBE_BYTES)
            if _is_binary_bytes(probe):
                return None
            rest = fh.read()
        raw = probe + rest
        return raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def scan_repo(repo_root: Path) -> list[dict[str, Any]]:
    """Scan ``repo_root`` for legacy CUL paths and content references."""
    root = repo_root.resolve()
    violations: list[dict[str, Any]] = []

    for rel_dir in SCAN_DIRS:
        base = root / rel_dir
        if not base.exists() or not base.is_dir():
            continue

        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            current_dir = Path(dirpath)

            # Check directory name itself for path regressions.
            if current_dir != base:
                rel_dir_posix = current_dir.relative_to(root).as_posix()
                dir_match = _find_match(current_dir.name)
                if dir_match is not None:
                    violations.append(
                        {
                            "file": rel_dir_posix,
                            "line": 0,
                            "rule": RULE_PATH,
                            "detail": f"matched legacy token {dir_match!r} in directory path",
                        }
                    )

            for filename in sorted(filenames):
                file_path = current_dir / filename
                rel_posix = file_path.relative_to(root).as_posix()

                path_match = _find_match(filename)
                if path_match is not None:
                    violations.append(
                        {
                            "file": rel_posix,
                            "line": 0,
                            "rule": RULE_PATH,
                            "detail": f"matched legacy token {path_match!r} in file path",
                        }
                    )

                content = _read_text_file(file_path)
                if content is None:
                    continue

                for line_no, line in enumerate(content.splitlines(), start=1):
                    match_text = _find_match(line)
                    if match_text is not None:
                        violations.append(
                            {
                                "file": rel_posix,
                                "line": line_no,
                                "rule": RULE_NAME,
                                "detail": f"matched legacy token {match_text!r}",
                            }
                        )

    violations.sort(key=lambda v: (v["file"], v["line"], v["rule"], v["detail"]))
    return violations


def build_report(repo_root: Path, violations: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the structured JSON report payload."""
    by_rule = dict(sorted(Counter(v["rule"] for v in violations).items()))
    return {
        "ok": len(violations) == 0,
        "repo_root": str(repo_root.resolve()),
        "counts": {
            "total": len(violations),
            "by_rule": by_rule,
        },
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CI anti-drift gate banning legacy CUL naming regressions.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory to scan (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout.",
    )
    args = parser.parse_args(argv)

    violations = scan_repo(args.repo_root)
    report = build_report(args.repo_root, violations)

    if args.json:
        print(json.dumps(report, indent=2))
    elif report["ok"]:
        print("OK: no_cul_gate passed")
    else:
        for v in violations:
            print(f"{v['file']}:{v['line']}: {v['rule']}: {v['detail']}")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
