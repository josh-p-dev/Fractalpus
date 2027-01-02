#!/usr/bin/env python3
"""Permanent CI anti-drift gate banning legacy CUL naming regressions.

Zero allowlist exceptions. Scans production code under ``fractalpus/`` and
``crates/fractalpus-ghost-hands/`` for legacy ``CUL`` identifiers in both
relative paths and text file contents.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

try:
    from scripts import _quality_gate_cli
except ImportError:
    import _quality_gate_cli  # type: ignore[no-redef]

SCAN_DIRS: tuple[str, ...] = (
    "fractalpus",
    "crates/fractalpus-ghost-hands",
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


def _flatten_changed_files(raw_groups: list[list[str]] | None) -> list[str]:
    if not raw_groups:
        return []
    result: list[str] = []
    for group in raw_groups:
        for item in group:
            for part in item.split(","):
                stripped = part.strip()
                if stripped:
                    result.append(stripped)
    return result


def _git_diff_files(repo_root: Path, base: str) -> list[str]:
    """Return changed file paths (relative to ``repo_root``) via ``git diff``."""
    candidates = [base]
    if base == "origin/main":
        candidates.append("HEAD")
    for ref in candidates:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "--name-only", "--diff-filter=ACMR", ref],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return []


def _scan_file(root: Path, file_path: Path, violations: list[dict[str, Any]]) -> None:
    rel_posix = file_path.relative_to(root).as_posix()

    path_match = _find_match(file_path.name)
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
        return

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


def scan_repo(repo_root: Path, changed_files: list[str] | None = None) -> list[dict[str, Any]]:
    """Scan ``repo_root`` for legacy CUL paths and content references.

    When ``changed_files`` is not ``None``, scan only those files (still
    restricted to ``SCAN_DIRS`` and preserving all rules).
    """
    root = repo_root.resolve()
    violations: list[dict[str, Any]] = []

    if changed_files is not None:
        scan_prefixes = tuple(f"{d}/" for d in SCAN_DIRS)
        seen_files: set[Path] = set()
        seen_dirs: set[Path] = set()
        for raw in changed_files:
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = root / candidate
            try:
                file_path = candidate.resolve()
                rel_posix = file_path.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            if any(part in SKIP_DIRS for part in Path(rel_posix).parts):
                continue
            matching_dir = next(
                (d for d, prefix in zip(SCAN_DIRS, scan_prefixes, strict=False) if rel_posix.startswith(prefix)),
                None,
            )
            if matching_dir is None or not file_path.is_file() or file_path in seen_files:
                continue
            seen_files.add(file_path)

            base = (root / matching_dir).resolve()
            parent = file_path.parent
            while parent != base and parent != root:
                if parent not in seen_dirs:
                    seen_dirs.add(parent)
                    dir_match = _find_match(parent.name)
                    if dir_match is not None:
                        violations.append(
                            {
                                "file": parent.relative_to(root).as_posix(),
                                "line": 0,
                                "rule": RULE_PATH,
                                "detail": f"matched legacy token {dir_match!r} in directory path",
                            }
                        )
                parent = parent.parent

            _scan_file(root, file_path, violations)

        violations.sort(key=lambda v: (v["file"], v["line"], v["rule"], v["detail"]))
        return violations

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
                _scan_file(root, current_dir / filename, violations)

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
    _quality_gate_cli.add_common_gate_args(
        parser,
        default_repo_root=Path(__file__).resolve().parent.parent,
        repo_root_type=Path,
        json_dest="json",
        changed_files_action="append",
    )
    parser.add_argument(
        "--git-diff",
        "--changed-only",
        dest="git_diff",
        action="store_true",
        help="Scan only files changed according to git diff against --base / --base-ref.",
    )
    parser.add_argument(
        "--base",
        "--base-ref",
        dest="base",
        default="origin/main",
        help="Git base ref for --git-diff / --changed-only (defaults to origin/main, falling back to HEAD).",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    changed_files: list[str] | None = None
    base_explicitly_set = any(
        arg in {"--base", "--base-ref"} or arg.startswith(("--base=", "--base-ref="))
        for arg in (argv if argv is not None else sys.argv[1:])
    )
    if args.changed_files is not None or args.git_diff or base_explicitly_set:
        changed_files = _flatten_changed_files(args.changed_files)
        if args.git_diff or base_explicitly_set:
            changed_files.extend(_git_diff_files(repo_root, args.base))
    violations = scan_repo(repo_root, changed_files=changed_files)
    report = build_report(repo_root, violations)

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
