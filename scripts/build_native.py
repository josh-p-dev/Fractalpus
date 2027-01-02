#!/usr/bin/env python3
"""Deterministic build-stamp generator for fractalpus-native.

Pure Python 3.10+ stdlib only. Zero hardcoded usernames or machine-local paths.

Extracts:
  - ``git_sha``: short git SHA (via ``git rev-parse --short HEAD``, or ``--git-sha``)
  - ``verb_digest``: 12-char lowercase hex SHA-256 of sorted CLI verbs parsed from
    ``fractalpus-native/cli/main.blood`` and ``fractalpus-native/cli/router.blood``
  - ``crate_count``: workspace member count parsed from ``fractalpus-native/workspace.blood``

Usage:
  python scripts/build_native.py --stamp-only --dry-run
  python scripts/build_native.py --stamp-only --dry-run --json
  python scripts/build_native.py --stamp-only --git-sha abc1234
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent
_GIT_SHA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_QUOTED_STR_RE = re.compile(r'"((?:\\.|[^"\\])*)"')
_REL_BUILD_STAMP = "fractalpus-native/cli/build_stamp.blood"
_REL_OPS_STAMP = ".ops/native_stamp.json"


def _strip_line_comments(source: str) -> str:
    """Strip ``//`` line comments while preserving quoted string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_str = False
    while i < n:
        ch = source[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            while i < n and source[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse_workspace_crate_count(workspace_blood: str) -> int:
    """Parse workspace member count from ``workspace.blood`` source text."""
    cleaned = _strip_line_comments(workspace_blood)
    match = re.search(r"\bmembers\s*:\s*\[", cleaned)
    if not match:
        raise ValueError("Could not find 'members: [...]' in workspace.blood.")
    start = match.end()
    end = cleaned.find("]", start)
    if end == -1:
        raise ValueError("Unterminated 'members: [...]' array in workspace.blood.")
    body = cleaned[start:end]
    members = _QUOTED_STR_RE.findall(body)
    return len(members)


def _extract_brace_block(source: str, open_brace_idx: int) -> str:
    """Return the contents strictly inside matching ``{ ... }`` braces."""
    depth = 0
    i = open_brace_idx
    n = len(source)
    in_str = False
    while i < n:
        ch = source[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace_idx + 1 : i]
        i += 1
    raise ValueError("Unterminated brace block in Blood source.")


def _split_top_level_arms(block: str) -> list[str]:
    """Collect LHS pattern fragments preceding ``=>`` at brace depth 0."""
    patterns: list[str] = []
    depth = 0
    i = 0
    n = len(block)
    in_str = False
    stmt_start = 0
    while i < n:
        ch = block[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
            if depth == 0:
                stmt_start = i + 1
        elif depth == 0 and ch == "," and i > stmt_start:
            stmt_start = i + 1
        elif depth == 0 and ch == "=" and i + 1 < n and block[i + 1] == ">":
            patterns.append(block[stmt_start:i])
            i += 2
            stmt_start = i
            continue
        i += 1
    return patterns


def parse_cli_verbs_from_blood(source: str) -> set[str]:
    """Extract top-level CLI verb literals from ``match cmd { ... }`` blocks."""
    cleaned = _strip_line_comments(source)
    verbs: set[str] = set()
    for match in re.finditer(r"\bmatch\s+cmd\s*\{", cleaned):
        block = _extract_brace_block(cleaned, match.end() - 1)
        for pattern in _split_top_level_arms(block):
            for literal in _QUOTED_STR_RE.findall(pattern):
                if literal:
                    verbs.add(literal)
    return verbs


def compute_verb_digest(verbs: set[str] | list[str] | tuple[str, ...]) -> str:
    """Return the 12-char lowercase hex SHA-256 of sorted CLI verbs."""
    sorted_verbs = sorted(set(verbs))
    payload = "\n".join(sorted_verbs).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:12]


def _validate_git_sha(raw_sha: str) -> str:
    cleaned = raw_sha.strip()
    if not _GIT_SHA_RE.match(cleaned):
        raise ValueError(f"Invalid git_sha value: {raw_sha!r}.")
    return cleaned


def resolve_git_sha(repo_root: Path, override_sha: str | None = None) -> str:
    """Return short git SHA from ``override_sha`` or ``git rev-parse --short HEAD``."""
    if override_sha is not None:
        return _validate_git_sha(override_sha)
    proc = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"git rev-parse --short HEAD failed: {detail}")
    return _validate_git_sha(proc.stdout)


def collect_build_stamp(
    repo_root: Path,
    *,
    git_sha: str | None = None,
) -> dict[str, Any]:
    """Compute ``{git_sha, verb_digest, crate_count}`` from the repo checkout."""
    native_root = repo_root / "fractalpus-native"
    main_blood = (native_root / "cli" / "main.blood").read_text(encoding="utf-8")
    router_blood = (native_root / "cli" / "router.blood").read_text(encoding="utf-8")
    workspace_blood = (native_root / "workspace.blood").read_text(encoding="utf-8")

    verbs = parse_cli_verbs_from_blood(main_blood) | parse_cli_verbs_from_blood(router_blood)
    return {
        "git_sha": resolve_git_sha(repo_root, override_sha=git_sha),
        "verb_digest": compute_verb_digest(verbs),
        "crate_count": parse_workspace_crate_count(workspace_blood),
    }


def render_build_stamp_blood(stamp: dict[str, Any]) -> str:
    """Render deterministic ``cli/build_stamp.blood`` source text."""
    git_sha = _validate_git_sha(str(stamp["git_sha"]))
    verb_digest = str(stamp["verb_digest"]).strip().lower()
    if not re.match(r"^[0-9a-f]{12}$", verb_digest):
        raise ValueError(f"Invalid verb_digest value: {verb_digest!r}.")
    crate_count = int(stamp["crate_count"])
    if crate_count < 0:
        raise ValueError(f"crate_count must be non-negative, got {crate_count}.")

    return (
        "// Generated by scripts/build_native.py — do not edit by hand.\n"
        "namespace fractalpus_cli\n"
        "\n"
        f'pub fn git_sha() -> str {{ "{git_sha}" }}\n'
        "\n"
        f'pub fn verb_digest() -> str {{ "{verb_digest}" }}\n'
        "\n"
        f"pub fn crate_count() -> u64 {{ {crate_count} }}\n"
    )


def _atomic_write_text(dest: Path, content: str) -> None:
    """Atomically write UTF-8 text to ``dest`` via temp file + ``os.replace``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".tmp.{dest.name}.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        tmp.write_text(content, encoding="utf-8", newline="\n")
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_build_stamp(
    repo_root: Path,
    stamp: dict[str, Any],
    blood_source: str,
) -> dict[str, str]:
    """Atomically write ``build_stamp.blood`` and ``.ops/native_stamp.json``."""
    stamp_blood_path = repo_root / _REL_BUILD_STAMP
    ops_stamp_path = repo_root / _REL_OPS_STAMP
    stamp_json = json.dumps(
        {
            "git_sha": stamp["git_sha"],
            "verb_digest": stamp["verb_digest"],
            "crate_count": stamp["crate_count"],
        },
        sort_keys=True,
        indent=2,
    )
    _atomic_write_text(stamp_blood_path, blood_source)
    _atomic_write_text(ops_stamp_path, stamp_json + "\n")
    return {
        "build_stamp_blood": _REL_BUILD_STAMP,
        "native_stamp_json": _REL_OPS_STAMP,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="build_native",
        description="Generate deterministic build_stamp.blood and .ops/native_stamp.json.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--git-sha",
        default=None,
        help="Override short git SHA instead of invoking git.",
    )
    parser.add_argument(
        "--stamp-only",
        action="store_true",
        help="Generate build stamp only (do not invoke native compilation).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Emit deterministic output without writing any files to disk.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root) if args.repo_root is not None else _DEFAULT_REPO_ROOT
    stamp = collect_build_stamp(repo_root, git_sha=args.git_sha)
    blood_source = render_build_stamp_blood(stamp)

    if not args.dry_run:
        write_build_stamp(repo_root, stamp, blood_source)

    if args.as_json:
        payload = {
            "ok": True,
            "stamp_only": bool(args.stamp_only),
            "dry_run": bool(args.dry_run),
            "git_sha": stamp["git_sha"],
            "verb_digest": stamp["verb_digest"],
            "crate_count": stamp["crate_count"],
            "outputs": [_REL_BUILD_STAMP, _REL_OPS_STAMP],
            "blood_source": blood_source,
        }
        print(json.dumps(payload, sort_keys=True))
    else:
        print(blood_source, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
