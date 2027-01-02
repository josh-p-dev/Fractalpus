#!/usr/bin/env python3
"""Fast AST gate ensuring subprocess calls pass Windows no-window flags."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path = [str(REPO_ROOT), *sys.path]

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:
    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        """Fallback when running outside the repository package path."""
        if sys.platform == "win32":
            return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
        return {}


SUBPROCESS_FUNCS = frozenset({"run", "Popen", "check_output", "check_call", "call"})
FLAG_NAMES = frozenset({"CREATE_NO_WINDOW", "WIN32_CREATE_NO_WINDOW"})
CREATE_NO_WINDOW_VALUE = 0x08000000
ALLOW_RE = re.compile(r"#\s*windows-no-window:\s*allow\s*\(\s*[^)\s][^)]*\)")
STRICT_RUNTIME_ROOTS: tuple[str, ...] = (
    "fractalpus/bus",
    "fractalpus/autopilot",
    "fractalpus/upgrade_cells",
    "fractalpus/release_train",
    "fractalpus/release_train.py",
    "fractalpus/smartscripts",
    "fractalpus/rsi",
    "fractalpus/ci_bottleneck_sensor.py",
    "fractalpus/immune",
    "fractalpus/quality",
    "fractalpus/release_parity_mirror.py",
    "fractalpus/auditor_cells",
    "fractalpus/architect",
    "fractalpus/consolidation",
    "fractalpus/chaos",
    "fractalpus/downstream_transfer_gate.py",
    "fractalpus/podcast",
)


def _expr_references_no_window(node: ast.AST | None, flag_vars: set[str]) -> bool:
    if node is None:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            if child.id in FLAG_NAMES or child.id in flag_vars:
                return True
        elif (isinstance(child, ast.Attribute) and child.attr in FLAG_NAMES) or (
            isinstance(child, ast.Constant)
            and isinstance(child.value, int)
            and not isinstance(child.value, bool)
            and (child.value & CREATE_NO_WINDOW_VALUE) == CREATE_NO_WINDOW_VALUE
        ):
            return True
    return False


def _is_silent_kwargs_call(node: ast.AST | None) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name) and func.id == "windows_silent_subprocess_kwargs":
        return True
    return isinstance(func, ast.Attribute) and func.attr == "windows_silent_subprocess_kwargs"


def _collect_scope_bindings(scope: ast.AST) -> tuple[set[str], set[str]]:
    """Collect variable names bound to silent kwargs or no-window creation flags."""
    kwargs_vars: set[str] = set()
    flag_vars: set[str] = set()

    for node in ast.walk(scope):
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if not targets:
                continue
            if _is_silent_kwargs_call(node.value):
                kwargs_vars.update(targets)
            if _expr_references_no_window(node.value, flag_vars):
                flag_vars.update(targets)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if _is_silent_kwargs_call(node.value):
                kwargs_vars.add(node.target.id)
            if _expr_references_no_window(node.value, flag_vars):
                flag_vars.add(node.target.id)
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and _expr_references_no_window(node.value, flag_vars)
        ):
            flag_vars.add(node.target.id)

    return kwargs_vars, flag_vars


def _collect_imports(tree: ast.Module) -> tuple[set[str], dict[str, str]]:
    """Return (subprocess module aliases, direct function alias -> canonical name)."""
    module_aliases: set[str] = set()
    func_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    module_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for alias in node.names:
                if alias.name in SUBPROCESS_FUNCS:
                    func_aliases[alias.asname or alias.name] = alias.name

    return module_aliases, func_aliases


def _match_subprocess_call(
    call: ast.Call,
    module_aliases: set[str],
    func_aliases: dict[str, str],
) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in module_aliases and func.attr in SUBPROCESS_FUNCS:
            return f"{func.value.id}.{func.attr}"
    elif isinstance(func, ast.Name) and func.id in func_aliases:
        return func.id
    return None


def _has_allow_comment(lines: list[str], start_line: int, end_line: int) -> bool:
    lo = max(1, start_line)
    hi = min(len(lines), end_line)
    for idx in range(lo - 1, hi):
        if ALLOW_RE.search(lines[idx]):
            return True
    return False


def _is_compliant_call(
    call: ast.Call,
    kwargs_vars: set[str],
    flag_vars: set[str],
    lines: list[str],
) -> bool:
    for kw in call.keywords:
        if kw.arg is None:
            if _is_silent_kwargs_call(kw.value):
                return True
            if isinstance(kw.value, ast.Name) and kw.value.id in kwargs_vars:
                return True
        elif kw.arg == "creationflags" and _expr_references_no_window(kw.value, flag_vars):
            return True

    end_line = getattr(call, "end_lineno", call.lineno) or call.lineno
    return _has_allow_comment(lines, call.lineno, end_line)


def _collect_os_kill_imports(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Return (os module aliases, direct kill function aliases)."""
    os_aliases: set[str] = set()
    kill_aliases: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name == "kill":
                    kill_aliases.add(alias.asname or alias.name)

    return os_aliases, kill_aliases


def _match_os_kill_call(
    call: ast.Call,
    os_aliases: set[str],
    kill_aliases: set[str],
) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in os_aliases and func.attr == "kill":
            return f"{func.value.id}.kill"
    elif isinstance(func, ast.Name) and func.id in kill_aliases:
        return func.id
    return None


def _scope_has_windows_kill_guard(scope: ast.AST) -> bool:
    """Return True if *scope* checks Windows platform (os.name == 'nt', sys.platform == 'win32') or uses OpenProcess."""
    for node in ast.walk(scope):
        if isinstance(node, ast.Attribute) and node.attr == "OpenProcess":
            return True
        if isinstance(node, ast.Compare):
            left_is_os_name = isinstance(node.left, ast.Attribute) and node.left.attr == "name"
            left_is_platform = isinstance(node.left, ast.Attribute) and node.left.attr == "platform"
            for comp in node.comparators:
                if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                    if left_is_os_name and comp.value == "nt":
                        return True
                    if left_is_platform and comp.value == "win32":
                        return True
    return False


def scan_file(path: Path) -> list[dict[str, Any]]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return []

    lines = source.splitlines()
    module_aliases, func_aliases = _collect_imports(tree)
    os_aliases, kill_aliases = _collect_os_kill_imports(tree)
    if not module_aliases and not func_aliases and not os_aliases and not kill_aliases:
        return []

    violations: list[dict[str, Any]] = []
    display_path = path.as_posix()

    def _visit_scope(scope: ast.AST) -> None:
        kwargs_vars, flag_vars = _collect_scope_bindings(scope)
        has_win_kill_guard = _scope_has_windows_kill_guard(scope)

        def _walk_body(node: ast.AST) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    _visit_scope(child)
                    continue
                if isinstance(child, ast.Call):
                    call_name = _match_subprocess_call(child, module_aliases, func_aliases)
                    if call_name and not _is_compliant_call(child, kwargs_vars, flag_vars, lines):
                        violations.append(
                            {
                                "file": display_path,
                                "line": child.lineno,
                                "call": call_name,
                                "message": f"{call_name} missing windows_silent_subprocess_kwargs() or CREATE_NO_WINDOW",
                            }
                        )
                    kill_name = _match_os_kill_call(child, os_aliases, kill_aliases)
                    if kill_name and not has_win_kill_guard:
                        end_line = getattr(child, "end_lineno", child.lineno) or child.lineno
                        if not _has_allow_comment(lines, child.lineno, end_line):
                            violations.append(
                                {
                                    "file": display_path,
                                    "line": child.lineno,
                                    "call": kill_name,
                                    "message": f"{kill_name} missing Windows os.name == 'nt' / sys.platform == 'win32' guard",
                                }
                            )
                _walk_body(child)

        _walk_body(scope)

    _visit_scope(tree)
    return violations


def _is_skipped_worktree_path(raw: str) -> bool:
    """Return True if path lives inside a nested ``.ops/worktrees/`` checkout."""
    norm = raw.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.startswith(".ops/worktrees/") or "/.ops/worktrees/" in norm


def _files_from_diff_base(diff_base: str) -> list[Path]:
    result = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", diff_base],
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if result.returncode != 0:
        return []

    files: list[Path] = []
    for raw in result.stdout.splitlines():
        rel = raw.strip()
        if not rel or not rel.endswith(".py") or _is_skipped_worktree_path(rel):
            continue
        candidate = Path(rel)
        if candidate.is_file():
            files.append(candidate)
    return files


def _files_from_git_diff(base_ref: str = "origin/main") -> list[Path]:
    """Return ``.py`` paths changed vs ``base_ref``, staged, or untracked."""
    commands = (
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base_ref],
        ["git", "diff", "--name-only", "--cached", "--diff-filter=ACMR"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    )
    files: list[Path] = []
    for cmd in commands:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if result.returncode != 0:
            continue
        for raw in result.stdout.splitlines():
            rel = raw.strip()
            if not rel or not rel.endswith(".py") or _is_skipped_worktree_path(rel):
                continue
            candidate = Path(rel)
            if candidate.is_file():
                files.append(candidate)
    return _dedupe_paths(files)


def _files_from_paths(raw_paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in raw_paths:
        if _is_skipped_worktree_path(raw):
            continue
        target = Path(raw)
        if not target.exists() and not target.is_absolute():
            candidate = REPO_ROOT / raw
            if candidate.exists():
                target = candidate
        if target.is_file() and target.suffix == ".py":
            files.append(target)
        elif target.is_dir():
            files.extend(
                sorted(
                    p
                    for p in target.rglob("*.py")
                    if p.is_file() and not _is_skipped_worktree_path(str(p))
                )
            )
    return files


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(path)
    return unique


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AST gate for Windows no-window subprocess calls.")
    parser.add_argument("--diff-base", help="Git ref to diff against (e.g. origin/main).")
    parser.add_argument("--base", default=None, help="Git ref for --git-diff (defaults to origin/main).")
    parser.add_argument(
        "--git-diff",
        action="store_true",
        help="Scan .py files changed vs --base (plus staged and untracked), skipping .ops/worktrees/.",
    )
    parser.add_argument("--paths", nargs="*", help="Python files or directories to scan.")
    parser.add_argument(
        "--changed-files",
        nargs="*",
        action="extend",
        default=None,
        help="Incremental list of changed Python file paths to scan.",
    )
    parser.add_argument(
        "--strict-roots",
        "--all-strict",
        dest="strict_roots",
        action="store_true",
        help="Scan all STRICT_RUNTIME_ROOTS packages.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    has_scoped_arg = any(
        (
            args.diff_base is not None,
            args.base is not None,
            args.git_diff,
            args.paths is not None,
            args.changed_files is not None,
        )
    )

    target_files: list[Path] = []
    if args.diff_base:
        target_files.extend(_files_from_diff_base(args.diff_base))
    if args.git_diff:
        git_base = args.base or args.diff_base or "origin/main"
        target_files.extend(_files_from_git_diff(base_ref=git_base))
    if args.paths:
        target_files.extend(_files_from_paths(args.paths))
    if args.changed_files:
        target_files.extend(_files_from_paths(args.changed_files))
    if args.strict_roots or not has_scoped_arg:
        target_files.extend(_files_from_paths(list(STRICT_RUNTIME_ROOTS)))

    target_files = _dedupe_paths(target_files)
    violations: list[dict[str, Any]] = []
    for path in target_files:
        violations.extend(scan_file(path))

    ok = len(violations) == 0
    if args.json:
        payload = {
            "ok": ok,
            "scanned_files": len(target_files),
            "violation_count": len(violations),
            "violations": violations,
        }
        print(json.dumps(payload, indent=2))
    elif ok:
        print(f"OK: {len(target_files)} file(s) scanned, 0 violations.")
    else:
        for v in violations:
            print(f"{v['file']}:{v['line']}: {v['message']}")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
