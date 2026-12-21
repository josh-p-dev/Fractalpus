"""Incremental AST-based CI test selector.

Pure Python 3.10+ stdlib, ``python -I`` compatible.
"""

from __future__ import annotations

import ast
import subprocess
from collections import deque
from pathlib import Path
from typing import Any

SCAN_DIRS = ("fractalpus", "scripts", "hooks", "tests")
FAIL_CLOSED_FILES = ("pyproject.toml", "fractalpus.config.json")
FAIL_CLOSED_PREFIXES = ("hooks/",)
CORE_FANOUT_THRESHOLD = 15


def _normalize_path(path_str: str) -> str:
    norm = path_str.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def discover_changed_files(repo_root: Path, base_ref: str = "origin/main") -> list[str]:
    """Return sorted, deduplicated repo-relative POSIX paths changed in git."""
    commands = [
        ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
        ["git", "diff", "--cached", "--name-only"],
        ["git", "diff", "--name-only"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ]
    changed: set[str] = set()
    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            continue
        if proc.returncode != 0:
            continue
        for raw_line in proc.stdout.splitlines():
            norm = _normalize_path(raw_line)
            if norm:
                changed.add(norm)
    return sorted(changed)


def _iter_py_files(repo_root: Path) -> list[str]:
    rel_paths: list[str] = []
    for scan_dir in SCAN_DIRS:
        base = repo_root / scan_dir
        if not base.is_dir():
            continue
        for py_file in base.rglob("*.py"):
            if "__pycache__" in py_file.parts:
                continue
            rel = py_file.relative_to(repo_root).as_posix()
            rel_paths.append(rel)
    return sorted(rel_paths)


def _module_lookup(rel_paths: list[str]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for rel in rel_paths:
        if rel.endswith("/__init__.py"):
            mod = rel[: -len("/__init__.py")].replace("/", ".")
            if mod:
                lookup[mod] = rel
        elif rel.endswith(".py"):
            mod = rel[: -len(".py")].replace("/", ".")
            if mod:
                lookup[mod] = rel
    return lookup


def _module_package(rel_path: str) -> str:
    if rel_path.endswith("/__init__.py"):
        return rel_path[: -len("/__init__.py")].replace("/", ".")
    parts = rel_path.split("/")
    if len(parts) <= 1:
        return ""
    return ".".join(parts[:-1])


def _resolve_import_from(
    node: ast.ImportFrom,
    current_rel: str,
    lookup: dict[str, str],
) -> set[str]:
    resolved: set[str] = set()
    if node.level > 0:
        pkg = _module_package(current_rel)
        pkg_parts = pkg.split(".") if pkg else []
        up = node.level - 1
        if up > len(pkg_parts):
            return resolved
        base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
        if node.module:
            base_mod = ".".join(base_parts + node.module.split("."))
        else:
            base_mod = ".".join(base_parts)
    else:
        base_mod = node.module or ""

    if base_mod and base_mod in lookup:
        resolved.add(lookup[base_mod])

    for alias in node.names:
        if alias.name == "*":
            continue
        candidate = f"{base_mod}.{alias.name}" if base_mod else alias.name
        if candidate in lookup:
            resolved.add(lookup[candidate])

    return resolved


def build_import_graph(repo_root: Path) -> dict[str, set[str]]:
    """Build a mapping of ``rel_path -> set_of_imported_rel_paths`` across SCAN_DIRS."""
    rel_paths = _iter_py_files(repo_root)
    lookup = _module_lookup(rel_paths)
    graph: dict[str, set[str]] = {rel: set() for rel in rel_paths}

    for rel in rel_paths:
        full_path = repo_root / rel
        try:
            source = full_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue

        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name in lookup:
                        imports.add(lookup[name])
                    # Also match parent packages if present
                    parts = name.split(".")
                    for i in range(1, len(parts)):
                        parent = ".".join(parts[:i])
                        if parent in lookup:
                            imports.add(lookup[parent])
            elif isinstance(node, ast.ImportFrom):
                imports.update(_resolve_import_from(node, rel, lookup))

        imports.discard(rel)
        graph[rel] = imports

    return graph


def _discover_all_tests(repo_root: Path) -> list[str]:
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    result: list[str] = []
    for py_file in tests_dir.rglob("test_*.py"):
        if "__pycache__" in py_file.parts:
            continue
        result.append(py_file.relative_to(repo_root).as_posix())
    return sorted(result)


def _is_test_file(rel_path: str) -> bool:
    return rel_path.startswith("tests/") and rel_path.endswith(".py")


def _parent_init_path(rel_path: str) -> str | None:
    parts = rel_path.split("/")
    if len(parts) <= 1:
        return None
    return "/".join(parts[:-1]) + "/__init__.py"


def _bfs_reverse(seeds: set[str], reverse_graph: dict[str, set[str]]) -> set[str]:
    visited = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        cur = queue.popleft()
        for importer in reverse_graph.get(cur, ()):
            if importer not in visited:
                visited.add(importer)
                queue.append(importer)
    return visited


def select_affected_tests(
    repo_root: Path,
    changed_files: list[str],
    force_all: bool = False,
) -> dict[str, Any]:
    """Select affected test files for ``changed_files`` with fail-closed fallbacks."""
    norm_changed = sorted({_normalize_path(f) for f in changed_files if _normalize_path(f)})
    all_tests = _discover_all_tests(repo_root)
    all_tests_set = set(all_tests)

    if force_all:
        return {
            "changed_files": norm_changed,
            "selected_tests": all_tests,
            "fallback_full_suite": True,
            "rationale": "Full suite requested (--all / force_all=True).",
        }

    triggers = [
        f
        for f in norm_changed
        if f in FAIL_CLOSED_FILES or any(f.startswith(p) for p in FAIL_CLOSED_PREFIXES)
    ]
    if triggers:
        return {
            "changed_files": norm_changed,
            "selected_tests": all_tests,
            "fallback_full_suite": True,
            "rationale": f"Fail-closed fallback triggered by: {', '.join(triggers)}.",
        }

    if any(f.startswith("tests/") and f.endswith("/conftest.py") or f == "tests/conftest.py" for f in norm_changed):
        return {
            "changed_files": norm_changed,
            "selected_tests": all_tests,
            "fallback_full_suite": True,
            "rationale": "Fail-closed fallback triggered by pytest conftest.py change.",
        }

    graph = build_import_graph(repo_root)
    reverse_graph: dict[str, set[str]] = {}
    for src, targets in graph.items():
        for tgt in targets:
            reverse_graph.setdefault(tgt, set()).add(src)

    changed_py = [f for f in norm_changed if f.endswith(".py")]
    existing_py: list[str] = []
    deleted_non_test_py: list[str] = []
    for f in changed_py:
        if (repo_root / f).exists():
            existing_py.append(f)
        elif not _is_test_file(f):
            deleted_non_test_py.append(f)

    seed_files: set[str] = set(existing_py)
    unresolvable_deleted: list[str] = []
    for f in deleted_non_test_py:
        parent_init = _parent_init_path(f)
        if parent_init and parent_init in graph and reverse_graph.get(parent_init):
            seed_files.add(parent_init)
        else:
            unresolvable_deleted.append(f)

    if unresolvable_deleted:
        return {
            "changed_files": norm_changed,
            "selected_tests": all_tests,
            "fallback_full_suite": True,
            "rationale": (
                "Fail-closed fallback triggered by deleted Python module(s) "
                f"without provable package dependents: {', '.join(unresolvable_deleted)}."
            ),
        }

    affected = _bfs_reverse(seed_files, reverse_graph)

    selected_tests: set[str] = {f for f in affected if f in all_tests_set}
    for f in existing_py:
        if _is_test_file(f):
            selected_tests.add(f)

    non_test_changed_py = [f for f in seed_files if not _is_test_file(f)]
    for src in non_test_changed_py:
        reachable = _bfs_reverse({src}, reverse_graph)
        reached_tests = {f for f in reachable if f in all_tests_set}
        if len(reached_tests) > CORE_FANOUT_THRESHOLD:
            return {
                "changed_files": norm_changed,
                "selected_tests": all_tests,
                "fallback_full_suite": True,
                "rationale": (
                    f"Core module fan-out fallback: {src} reaches "
                    f"{len(reached_tests)} test files (threshold {CORE_FANOUT_THRESHOLD})."
                ),
            }

    if (
        non_test_changed_py
        and all_tests
        and len(selected_tests) > max(CORE_FANOUT_THRESHOLD, len(all_tests) // 2)
    ):
        return {
            "changed_files": norm_changed,
            "selected_tests": all_tests,
            "fallback_full_suite": True,
            "rationale": (
                f"Aggregate fan-out fallback: {len(selected_tests)} of "
                f"{len(all_tests)} test files selected."
            ),
        }

    if not changed_py:
        rationale = "No Python files changed; 0 affected tests selected."
    else:
        rationale = (
            f"Selected {len(selected_tests)} affected test file(s) from "
            f"{len(changed_py)} changed Python file(s) via AST import graph."
        )

    return {
        "changed_files": norm_changed,
        "selected_tests": sorted(selected_tests),
        "fallback_full_suite": False,
        "rationale": rationale,
    }
