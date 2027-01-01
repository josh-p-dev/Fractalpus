#!/usr/bin/env python3
"""Select covering pytest test files for changed Python files via AST import analysis.

Pure Python stdlib only. Caches parsed import sets in the system temp directory
keyed by a hash of the resolved repository root so working trees stay clean.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import posixpath
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

CACHE_VERSION = 1


def normalize_rel_path(path: str) -> str:
    """Normalize a path to a POSIX-style relative path without leading './'."""
    p = path.strip().replace("\\", "/")
    if not p:
        return ""
    while p.startswith("./"):
        p = p[2:]
    p = posixpath.normpath(p)
    if p == ".":
        return ""
    return p.lstrip("/")


def is_test_file_path(rel_path: str) -> bool:
    """Return True if a normalized relative path refers to a tests/**/test_*.py file."""
    if not rel_path.startswith("tests/") or not rel_path.endswith(".py"):
        return False
    basename = posixpath.basename(rel_path)
    return basename.startswith("test_")


def module_targets_for_path(rel_path: str) -> set[str]:
    """Map a normalized relative Python file path to candidate imported module names."""
    if not rel_path.endswith(".py"):
        return set()
    targets: set[str] = set()
    mod = rel_path[:-3].replace("/", ".")
    targets.add(mod)

    if mod.endswith(".__init__"):
        parent = mod[: -len(".__init__")]
        if parent:
            targets.add(parent)

    if rel_path.startswith("scripts/"):
        short = mod[len("scripts.") :]
        if short:
            targets.add(short)
            if short.endswith(".__init__"):
                short_parent = short[: -len(".__init__")]
                if short_parent:
                    targets.add(short_parent)

    return targets


def extract_imports_from_source(source: str, rel_path: str) -> set[str]:
    """Parse Python source with ast.parse and return imported module/symbol names."""
    tree = ast.parse(source, filename=rel_path)
    parts = rel_path.split("/")
    pkg_parts = parts[:-1]
    imports: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name:
                    imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = ""
            if node.level > 0:
                ascend = node.level - 1
                if ascend <= len(pkg_parts):
                    resolved_parts = pkg_parts[: len(pkg_parts) - ascend]
                    if node.module:
                        base = ".".join(resolved_parts + node.module.split("."))
                    else:
                        base = ".".join(resolved_parts)
                elif node.module:
                    base = node.module
            else:
                base = node.module or ""

            if base:
                imports.add(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                if base:
                    imports.add(f"{base}.{alias.name}")
                elif alias.name:
                    imports.add(alias.name)

    return imports


def _cache_path_for_repo(repo_root: Path) -> Path:
    resolved = str(repo_root.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"fast_gate_test_selector_{digest}.json"


def _load_cache(cache_path: Path) -> dict[str, list[Any]]:
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == CACHE_VERSION:
            entries = data.get("entries")
            if isinstance(entries, dict):
                return entries
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {}


def _save_cache(cache_path: Path, entries: dict[str, list[Any]]) -> None:
    payload = json.dumps({"version": CACHE_VERSION, "entries": entries}, separators=(",", ":"))
    tmp_path = cache_path.with_suffix(f".tmp.{os.getpid()}")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, cache_path)
    except OSError:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def _iter_test_files(tests_dir: Path, repo_root: Path) -> list[tuple[str, str, int, int]]:
    """Return list of (rel_posix_path, abs_path, mtime_ns, size) for tests/**/test_*.py."""
    results: list[tuple[str, str, int, int]] = []
    if not tests_dir.is_dir():
        return results

    root_str = str(repo_root)
    prefix_len = len(root_str) + (0 if root_str.endswith(os.sep) else 1)

    stack = [str(tests_dir)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if name != "__pycache__" and not name.startswith("."):
                            stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False) and name.startswith("test_") and name.endswith(".py"):
                        st = entry.stat(follow_symlinks=False)
                        rel = entry.path[prefix_len:].replace("\\", "/")
                        results.append((rel, entry.path, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    return results


def _git_diff_files(repo_root: Path, ref: str) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", ref],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git diff --name-only {ref!r} failed ({proc.returncode}): {proc.stderr.strip()}"
        )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def select_tests(
    repo_root: Path,
    changed_files: list[str],
    *,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Select covering test files for the given changed file paths."""
    t0 = time.perf_counter()
    resolved_root = repo_root.resolve()

    normalized_changed: list[str] = []
    seen_changed: set[str] = set()
    for raw in changed_files:
        norm = normalize_rel_path(raw)
        if norm and norm not in seen_changed:
            seen_changed.add(norm)
            normalized_changed.append(norm)
    normalized_changed.sort()

    selected: set[str] = set()
    target_modules: set[str] = set()
    for rel in normalized_changed:
        if is_test_file_path(rel):
            selected.add(rel)
        target_modules.update(module_targets_for_path(rel))

    cache_path = _cache_path_for_repo(resolved_root)
    cache_entries = _load_cache(cache_path) if use_cache else {}
    new_cache: dict[str, list[Any]] = {}
    cache_hits = 0
    cache_misses = 0
    dirty = False

    tests_dir = resolved_root / "tests"
    test_files = _iter_test_files(tests_dir, resolved_root)

    for rel, abs_path, mtime_ns, size in test_files:
        cached = cache_entries.get(rel)
        if (
            use_cache
            and isinstance(cached, list)
            and len(cached) == 3
            and cached[0] == mtime_ns
            and cached[1] == size
        ):
            imports = cached[2]
            cache_hits += 1
        else:
            try:
                source = Path(abs_path).read_text(encoding="utf-8", errors="ignore")
                imports_set = extract_imports_from_source(source, rel)
            except (SyntaxError, OSError):
                imports_set = set()
            imports = sorted(imports_set)
            cache_misses += 1
            dirty = True

        new_cache[rel] = [mtime_ns, size, imports]

        if target_modules and rel not in selected:
            for mod in imports:
                if mod in target_modules:
                    selected.add(rel)
                    break

    if use_cache and (dirty or len(new_cache) != len(cache_entries)):
        _save_cache(cache_path, new_cache)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "tests": sorted(selected),
        "changed_files": normalized_changed,
        "elapsed_ms": elapsed_ms,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Select covering pytest test files for changed Python files via AST import analysis."
    )
    parser.add_argument(
        "--changed-files",
        nargs="+",
        action="extend",
        default=[],
        help="Changed file paths (repeatable and space-separated).",
    )
    parser.add_argument(
        "--git-diff",
        nargs="?",
        const="origin/main",
        default=None,
        help="Include changed files from 'git diff --name-only <ref>' (default: origin/main).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--repo-root",
        default=os.getcwd(),
        help="Repository root directory (default: current working directory).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root).resolve()

    changed: list[str] = list(args.changed_files)
    if args.git_diff is not None:
        try:
            changed.extend(_git_diff_files(repo_root, args.git_diff))
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    result = select_tests(repo_root, changed)
    if args.emit_json:
        print(json.dumps(result, indent=2))
    else:
        for test_path in result["tests"]:
            print(test_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
