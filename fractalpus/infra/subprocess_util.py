"""Universal Windows headless subprocess helpers and fast AST regression gate.

Composes with :mod:`fractalpus.infra.win_headless_spawn` to provide:
- ``headless_creationflags`` / ``headless_subprocess_kwargs``
- ``run_hidden`` / ``popen_hidden`` (with ``ERROR_ACCESS_DENIED`` fallback for
  ``CREATE_BREAKAWAY_FROM_JOB`` on Windows)
- Pure-stdlib AST scanner (``scan_source_for_unprotected_subprocesses`` and
  ``scan_paths_for_unprotected_subprocesses``) with baseline allowlist support
  and a CLI entrypoint (``python -m fractalpus.infra.subprocess_util``).
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from fractalpus.infra.win_headless_spawn import (
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_CONSOLE,
    WIN32_CREATE_NEW_PROCESS_GROUP,
    WIN32_CREATE_NO_WINDOW,
    WIN32_DETACHED_PROCESS,
    WIN32_STARTF_USESHOWWINDOW,
    WIN32_SW_HIDE,
    headless_popen_kwargs,
)

_WIN32_ERROR_ACCESS_DENIED = 5
_PRAGMA_OK = "headless-spawn-ok"

_SUBPROCESS_CALL_NAMES: frozenset[str] = frozenset(
    {"run", "Popen", "call", "check_call", "check_output"}
)
_GUARDED_KWARGS_HELPERS: frozenset[str] = frozenset(
    {
        "headless_subprocess_kwargs",
        "headless_popen_kwargs",
        "windows_silent_subprocess_kwargs",
    }
)
_GUARDED_FLAGS_HELPERS: frozenset[str] = frozenset({"headless_creationflags"})
_NO_WINDOW_NAMES: frozenset[str] = frozenset(
    {"CREATE_NO_WINDOW", "WIN32_CREATE_NO_WINDOW"}
)
_CONFLICTING_FLAG_NAMES: frozenset[str] = frozenset(
    {
        "CREATE_NEW_CONSOLE",
        "WIN32_CREATE_NEW_CONSOLE",
        "DETACHED_PROCESS",
        "WIN32_DETACHED_PROCESS",
    }
)
_DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        ".ops",
        "tests",
        ".worktrees",
        "node_modules",
    }
)

__all__ = [
    "SubprocessAuditReport",
    "SubprocessViolation",
    "WIN32_CREATE_BREAKAWAY_FROM_JOB",
    "WIN32_CREATE_NEW_CONSOLE",
    "WIN32_CREATE_NEW_PROCESS_GROUP",
    "WIN32_CREATE_NO_WINDOW",
    "WIN32_DETACHED_PROCESS",
    "WIN32_STARTF_USESHOWWINDOW",
    "WIN32_SW_HIDE",
    "headless_creationflags",
    "headless_subprocess_kwargs",
    "main",
    "popen_hidden",
    "run_hidden",
    "scan_paths_for_unprotected_subprocesses",
    "scan_source_for_unprotected_subprocesses",
]


def headless_creationflags(
    creationflags: int = 0,
    *,
    daemon: bool = False,
    breakaway_from_job: bool = False,
    platform: str | None = None,
) -> int:
    """Return Win32 creationflags with ``CREATE_NO_WINDOW`` set and conflicts stripped.

    Returns ``0`` on non-``win32`` platforms.
    """
    target_platform = platform if platform is not None else sys.platform
    if target_platform != "win32":
        return 0
    flags = (
        int(creationflags) & ~(WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE)
    ) | WIN32_CREATE_NO_WINDOW
    if daemon:
        flags |= WIN32_CREATE_NEW_PROCESS_GROUP
    if breakaway_from_job:
        flags |= WIN32_CREATE_BREAKAWAY_FROM_JOB
    return flags


def headless_subprocess_kwargs(
    creationflags: int = 0,
    *,
    daemon: bool = False,
    breakaway_from_job: bool = False,
    platform: str | None = None,
    startupinfo: Any = None,
) -> dict[str, Any]:
    """Return universal hidden-console ``subprocess`` keyword arguments.

    On ``win32``, returns ``creationflags`` (with ``CREATE_NO_WINDOW`` and
    conflicting console flags stripped) plus a hidden ``STARTUPINFO``
    (``STARTF_USESHOWWINDOW`` + ``SW_HIDE``).
    On POSIX, returns ``{"start_new_session": True}`` when ``daemon=True``,
    else ``{}``.
    """
    return headless_popen_kwargs(
        creationflags=creationflags,
        daemon=daemon,
        breakaway_from_job=breakaway_from_job,
        platform=platform,
        startupinfo=startupinfo,
    )


def run_hidden(
    cmd: Sequence[str] | str,
    *,
    timeout: float | None = None,
    capture_output: bool = True,
    text: bool = True,
    check: bool = False,
    daemon: bool = False,
    platform: str | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """Universal hidden-console wrapper around :func:`subprocess.run`."""
    creationflags = kwargs.pop("creationflags", 0)
    startupinfo = kwargs.pop("startupinfo", None)
    spawn_kwargs = headless_subprocess_kwargs(
        creationflags=creationflags,
        daemon=daemon,
        platform=platform,
        startupinfo=startupinfo,
    )
    merged_kwargs = {**kwargs, **spawn_kwargs}
    return subprocess.run(  # headless-spawn-ok
        cmd,
        timeout=timeout,
        capture_output=capture_output,
        text=text,
        check=check,
        **merged_kwargs,
    )


def popen_hidden(
    cmd: Sequence[str] | str,
    *,
    daemon: bool = False,
    breakaway_from_job: bool = False,
    platform: str | None = None,
    **kwargs: Any,
) -> subprocess.Popen[Any]:
    """Universal hidden-console wrapper around :class:`subprocess.Popen`.

    On Windows, if ``breakaway_from_job=True`` fails with ``PermissionError``
    or ``OSError(winerror=5)`` (``ERROR_ACCESS_DENIED``), retries once without
    ``CREATE_BREAKAWAY_FROM_JOB`` while keeping ``CREATE_NO_WINDOW`` and hidden
    ``STARTUPINFO``.
    """
    target_platform = platform if platform is not None else sys.platform
    creationflags = kwargs.pop("creationflags", 0)
    if not breakaway_from_job:
        creationflags = int(creationflags) & ~WIN32_CREATE_BREAKAWAY_FROM_JOB
    startupinfo = kwargs.pop("startupinfo", None)
    spawn_kwargs = headless_subprocess_kwargs(
        creationflags=creationflags,
        daemon=daemon,
        breakaway_from_job=breakaway_from_job,
        platform=platform,
        startupinfo=startupinfo,
    )
    merged_kwargs = {**kwargs, **spawn_kwargs}
    try:
        return subprocess.Popen(cmd, **merged_kwargs)  # headless-spawn-ok
    except OSError as exc:
        is_access_denied = isinstance(exc, PermissionError) or (
            getattr(exc, "winerror", None) == _WIN32_ERROR_ACCESS_DENIED
        )
        if target_platform == "win32" and breakaway_from_job and is_access_denied:
            fallback_flags = int(creationflags) & ~WIN32_CREATE_BREAKAWAY_FROM_JOB
            fallback_spawn = headless_subprocess_kwargs(
                creationflags=fallback_flags,
                daemon=daemon,
                breakaway_from_job=False,
                platform=platform,
                startupinfo=startupinfo,
            )
            fallback_kwargs = {**kwargs, **fallback_spawn}
            return subprocess.Popen(cmd, **fallback_kwargs)  # headless-spawn-ok
        raise


@dataclass(frozen=True)
class SubprocessViolation:
    """Single unprotected or conflicting subprocess invocation found by AST scan."""

    path: str
    line: int
    col: int
    call_name: str
    reason: str
    snippet: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "line": self.line,
            "col": self.col,
            "call_name": self.call_name,
            "reason": self.reason,
            "snippet": self.snippet,
        }


@dataclass(frozen=True)
class SubprocessAuditReport:
    """Aggregated result of scanning files/paths for unprotected subprocess calls."""

    scanned_files: int
    violations: list[SubprocessViolation]
    baseline_suppressed: int
    new_violations: list[SubprocessViolation]
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned_files": self.scanned_files,
            "violations_count": len(self.violations),
            "baseline_suppressed": self.baseline_suppressed,
            "new_violations_count": len(self.new_violations),
            "passed": self.passed,
            "violations": [v.to_dict() for v in self.violations],
            "new_violations": [v.to_dict() for v in self.new_violations],
        }


def _call_tail_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _collect_subprocess_imports(tree: ast.AST) -> tuple[set[str], dict[str, str]]:
    mod_aliases: set[str] = {"subprocess"}
    direct_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    mod_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for alias in node.names:
                if alias.name in _SUBPROCESS_CALL_NAMES:
                    direct_aliases[alias.asname or alias.name] = alias.name
    return mod_aliases, direct_aliases


def _classify_subprocess_call(
    call: ast.Call,
    mod_aliases: set[str],
    direct_aliases: dict[str, str],
) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in mod_aliases and func.attr in _SUBPROCESS_CALL_NAMES:
            return f"subprocess.{func.attr}"
    elif isinstance(func, ast.Name) and func.id in direct_aliases:
        return f"subprocess.{direct_aliases[func.id]}"
    return None


def _has_guarded_kwargs_unpack(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg is None and isinstance(kw.value, ast.Call):
            if _call_tail_name(kw.value.func) in _GUARDED_KWARGS_HELPERS:
                return True
    return False


def _inspect_creationflags_expr(node: ast.AST) -> tuple[bool, bool, bool]:
    """Return ``(uses_safe_helper, has_no_window, has_conflicting)``.

    Ignores bitwise-inverted (``~``) operands so ``flags & ~CREATE_NO_WINDOW``
    does not count as setting ``CREATE_NO_WINDOW``.
    """
    if isinstance(node, ast.Call) and _call_tail_name(node.func) in _GUARDED_FLAGS_HELPERS:
        return True, True, False

    has_no_window = False
    has_conflicting = False

    def _visit(sub: ast.AST) -> None:
        nonlocal has_no_window, has_conflicting
        if isinstance(sub, ast.UnaryOp) and isinstance(sub.op, ast.Invert):
            return
        if isinstance(sub, ast.Call) and _call_tail_name(sub.func) in _GUARDED_FLAGS_HELPERS:
            has_no_window = True
            return
        if isinstance(sub, ast.Name):
            if sub.id in _NO_WINDOW_NAMES:
                has_no_window = True
            elif sub.id in _CONFLICTING_FLAG_NAMES:
                has_conflicting = True
            return
        if isinstance(sub, ast.Attribute):
            if sub.attr in _NO_WINDOW_NAMES:
                has_no_window = True
            elif sub.attr in _CONFLICTING_FLAG_NAMES:
                has_conflicting = True
            return
        if isinstance(sub, ast.Constant) and isinstance(sub.value, int) and not isinstance(sub.value, bool):
            val = sub.value
            if val & WIN32_CREATE_NO_WINDOW:
                has_no_window = True
            if val & (WIN32_CREATE_NEW_CONSOLE | WIN32_DETACHED_PROCESS):
                has_conflicting = True
            return
        if isinstance(sub, ast.Call) and _call_tail_name(sub.func) == "getattr" and len(sub.args) >= 2:
            attr_arg = sub.args[1]
            if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str):
                if attr_arg.value in _NO_WINDOW_NAMES:
                    has_no_window = True
                elif attr_arg.value in _CONFLICTING_FLAG_NAMES:
                    has_conflicting = True
        for child in ast.iter_child_nodes(sub):
            _visit(child)

    _visit(node)
    return False, has_no_window, has_conflicting


def scan_source_for_unprotected_subprocesses(
    source: str,
    *,
    path: str = "<string>",
) -> list[SubprocessViolation]:
    """Scan Python source text for unprotected or conflicting subprocess calls."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError:
        return []

    lines = source.splitlines()
    mod_aliases, direct_aliases = _collect_subprocess_imports(tree)
    violations: list[SubprocessViolation] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        call_name = _classify_subprocess_call(node, mod_aliases, direct_aliases)
        if call_name is None:
            continue

        lineno = getattr(node, "lineno", 1)
        col = getattr(node, "col_offset", 0)
        line_text = lines[lineno - 1] if 1 <= lineno <= len(lines) else ""
        if _PRAGMA_OK in line_text:
            continue

        guarded_unpack = _has_guarded_kwargs_unpack(node)
        uses_safe_helper = False
        has_no_window = False
        has_conflicting = False

        for kw in node.keywords:
            if kw.arg == "creationflags":
                safe_helper, nw, conf = _inspect_creationflags_expr(kw.value)
                uses_safe_helper = uses_safe_helper or safe_helper
                has_no_window = has_no_window or nw
                has_conflicting = has_conflicting or conf

        if has_conflicting and not uses_safe_helper:
            violations.append(
                SubprocessViolation(
                    path=path,
                    line=lineno,
                    col=col,
                    call_name=call_name,
                    reason=(
                        "Conflicting CREATE_NEW_CONSOLE/DETACHED_PROCESS flag passed "
                        "without stripping via headless_creationflags() or headless_subprocess_kwargs()."
                    ),
                    snippet=line_text.strip(),
                )
            )
            continue

        if guarded_unpack or uses_safe_helper or has_no_window:
            continue

        violations.append(
            SubprocessViolation(
                path=path,
                line=lineno,
                col=col,
                call_name=call_name,
                reason=(
                    f"Unprotected {call_name} call missing CREATE_NO_WINDOW, "
                    "headless_creationflags(), headless_subprocess_kwargs(), or "
                    "# headless-spawn-ok pragma."
                ),
                snippet=line_text.strip(),
            )
        )

    violations.sort(key=lambda v: (v.path, v.line, v.col, v.call_name))
    return violations


def _normalize_rel_path(file_path: Path, repo_root: Path | None) -> str:
    if repo_root is not None:
        try:
            return file_path.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            pass
    return file_path.as_posix()


def _iter_target_python_files(paths: Iterable[Path | str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        target = Path(raw)
        if not target.exists():
            continue
        if target.is_file():
            if target.suffix == ".py":
                resolved = target.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(target)
            continue
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(d for d in dirnames if d not in _DEFAULT_SKIP_DIRS)
            for fname in sorted(filenames):
                if not fname.endswith(".py"):
                    continue
                fpath = Path(dirpath) / fname
                resolved = fpath.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(fpath)
    return files


def scan_paths_for_unprotected_subprocesses(
    paths: Path | str | Iterable[Path | str],
    *,
    baseline_paths: Collection[str] | None = None,
    repo_root: Path | None = None,
) -> SubprocessAuditReport:
    """Scan files or directories for unprotected subprocess calls with baseline filtering."""
    path_list: list[Path | str] = [paths] if isinstance(paths, (Path, str)) else list(paths)
    py_files = _iter_target_python_files(path_list)
    normalized_baseline: set[str] = {
        Path(p).as_posix().lstrip("./") for p in (baseline_paths or ())
    }

    all_violations: list[SubprocessViolation] = []
    new_violations: list[SubprocessViolation] = []
    baseline_suppressed = 0

    for fpath in py_files:
        try:
            source = fpath.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        rel_path = _normalize_rel_path(fpath, repo_root)
        file_violations = scan_source_for_unprotected_subprocesses(source, path=rel_path)
        for violation in file_violations:
            all_violations.append(violation)
            norm_vpath = violation.path.lstrip("./")
            if norm_vpath in normalized_baseline:
                baseline_suppressed += 1
            else:
                new_violations.append(violation)

    all_violations.sort(key=lambda v: (v.path, v.line, v.col, v.call_name))
    new_violations.sort(key=lambda v: (v.path, v.line, v.col, v.call_name))

    return SubprocessAuditReport(
        scanned_files=len(py_files),
        violations=all_violations,
        baseline_suppressed=baseline_suppressed,
        new_violations=new_violations,
        passed=len(new_violations) == 0,
    )


def _load_baseline_file(baseline_file: Path) -> set[str]:
    text = baseline_file.read_text(encoding="utf-8-sig")
    stripped = text.strip()
    if not stripped:
        return set()
    if stripped.startswith("[") or stripped.startswith("{"):
        data = json.loads(stripped)
        if isinstance(data, list):
            return {str(item) for item in data if str(item).strip()}
        if isinstance(data, dict) and isinstance(data.get("baseline_paths"), list):
            return {str(item) for item in data["baseline_paths"] if str(item).strip()}
    return {
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint: ``python -m fractalpus.infra.subprocess_util --check ... --json``."""
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.infra.subprocess_util",
        description="AST gate for unprotected Windows subprocess console spawns.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=["."],
        help="Files or directories to scan (default: current directory).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if any non-baseline violations are found.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON report.",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Optional newline- or JSON-formatted baseline allowlist of legacy paths.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Optional repository root used to normalize violation paths.",
    )
    args = parser.parse_args(argv)

    baseline_paths = _load_baseline_file(args.baseline) if args.baseline is not None else None
    repo_root = args.repo_root if args.repo_root is not None else Path.cwd()
    report = scan_paths_for_unprotected_subprocesses(
        args.paths,
        baseline_paths=baseline_paths,
        repo_root=repo_root,
    )

    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        status = "PASS" if report.passed else "FAIL"
        print(
            f"[{status}] scanned={report.scanned_files} "
            f"violations={len(report.violations)} "
            f"suppressed={report.baseline_suppressed} "
            f"new={len(report.new_violations)}"
        )
        for v in report.new_violations:
            print(f"  {v.path}:{v.line}:{v.col}: {v.call_name} - {v.reason}")

    if args.check and not report.passed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
