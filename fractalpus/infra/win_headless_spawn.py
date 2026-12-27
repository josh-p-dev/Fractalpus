"""Pure-stdlib Windows headless subprocess spawning and console-popup auditor.

Provides Win32 creation-flag helpers that prevent transient console window
popups (``cmd.exe`` / ``conhost.exe`` flashes) on Windows while keeping POSIX
semantics clean, plus an AST-based repository auditor that detects unguarded
``subprocess.Popen`` / ``subprocess.run`` calls.
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

WIN32_CREATE_NO_WINDOW: int = 0x08000000
WIN32_DETACHED_PROCESS: int = 0x00000008
WIN32_CREATE_NEW_CONSOLE: int = 0x00000010
WIN32_CREATE_NEW_PROCESS_GROUP: int = 0x00000200
WIN32_CREATE_BREAKAWAY_FROM_JOB: int = 0x01000000
WIN32_STARTF_USESHOWWINDOW: int = 0x00000001
WIN32_SW_HIDE: int = 0

_WIN32_ERROR_ACCESS_DENIED = 5
_ORGAN_ID = "fractalpus.infra.win_headless_spawn"
_DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "target",
        "dist",
        "build",
        ".ops",
        ".pytest_cache",
        "tests",
    }
)
_GUARDED_HELPER_NAMES: frozenset[str] = frozenset(
    {
        "headless_popen_kwargs",
        "windows_silent_subprocess_kwargs",
        "popen_headless_daemon",
        "run_headless",
    }
)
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
_PROCESS_GROUP_NAMES: frozenset[str] = frozenset(
    {"CREATE_NEW_PROCESS_GROUP", "WIN32_CREATE_NEW_PROCESS_GROUP"}
)
_PRAGMA_OK = "headless-spawn-ok"

__all__ = [
    "WIN32_CREATE_BREAKAWAY_FROM_JOB",
    "WIN32_CREATE_NEW_CONSOLE",
    "WIN32_CREATE_NEW_PROCESS_GROUP",
    "WIN32_CREATE_NO_WINDOW",
    "WIN32_DETACHED_PROCESS",
    "WIN32_STARTF_USESHOWWINDOW",
    "WIN32_SW_HIDE",
    "audit_windows_console_popups",
    "headless_popen_kwargs",
    "popen_headless_daemon",
    "run_headless",
]


def _configure_hidden_startupinfo(startupinfo: Any = None) -> Any:
    """Return a STARTUPINFO-compatible object configured to hide windows."""
    if startupinfo is not None:
        si = startupinfo
    elif hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
    else:
        si = SimpleNamespace(dwFlags=0, wShowWindow=0)
    si.dwFlags = int(getattr(si, "dwFlags", 0)) | WIN32_STARTF_USESHOWWINDOW
    si.wShowWindow = WIN32_SW_HIDE
    return si


def headless_popen_kwargs(
    creationflags: int = 0,
    *,
    daemon: bool = False,
    breakaway_from_job: bool = False,
    platform: str | None = None,
    startupinfo: Any = None,
) -> dict[str, Any]:
    """Return ``subprocess`` keyword arguments for zero-console-popup execution.

    On ``win32``:
    - Strips conflicting ``CREATE_NEW_CONSOLE`` and ``DETACHED_PROCESS`` flags.
    - Sets ``CREATE_NO_WINDOW`` (``0x08000000``).
    - Adds ``CREATE_NEW_PROCESS_GROUP`` when ``daemon=True``.
    - Adds ``CREATE_BREAKAWAY_FROM_JOB`` when ``breakaway_from_job=True``.
    - Configures ``startupinfo`` with ``STARTF_USESHOWWINDOW`` and ``SW_HIDE``.

    On POSIX (``target_platform != "win32"``):
    - Never sets Windows ``creationflags`` or ``startupinfo``.
    - Returns ``{"start_new_session": True}`` when ``daemon=True``, else ``{}``.
    """
    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        flags = (
            int(creationflags)
            & ~(WIN32_CREATE_NEW_CONSOLE | WIN32_DETACHED_PROCESS)
        ) | WIN32_CREATE_NO_WINDOW
        if daemon:
            flags |= WIN32_CREATE_NEW_PROCESS_GROUP
        if breakaway_from_job:
            flags |= WIN32_CREATE_BREAKAWAY_FROM_JOB
        return {
            "creationflags": flags,
            "startupinfo": _configure_hidden_startupinfo(startupinfo),
        }
    if daemon:
        return {"start_new_session": True}
    return {}


def run_headless(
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
    """Run a subprocess without spawning a visible console window on Windows."""
    creationflags = kwargs.pop("creationflags", 0)
    startupinfo = kwargs.pop("startupinfo", None)
    spawn_kwargs = headless_popen_kwargs(
        creationflags=creationflags,
        daemon=daemon,
        platform=platform,
        startupinfo=startupinfo,
    )
    merged_kwargs = {**kwargs, **spawn_kwargs}
    return subprocess.run(
        cmd,
        timeout=timeout,
        capture_output=capture_output,
        text=text,
        check=check,
        **merged_kwargs,
    )


def popen_headless_daemon(
    cmd: Sequence[str] | str,
    *,
    breakaway_from_job: bool = True,
    stdin: Any = subprocess.DEVNULL,
    stdout: Any = subprocess.DEVNULL,
    stderr: Any = subprocess.DEVNULL,
    platform: str | None = None,
    **kwargs: Any,
) -> subprocess.Popen[Any]:
    """Spawn a detached background daemon without console window popups.

    On Windows, if ``breakaway_from_job=True`` fails with ``PermissionError``
    or ``OSError(winerror=5)`` (``ERROR_ACCESS_DENIED``), retries once without
    ``WIN32_CREATE_BREAKAWAY_FROM_JOB`` while keeping ``CREATE_NO_WINDOW``,
    ``CREATE_NEW_PROCESS_GROUP``, and hidden ``STARTUPINFO``.
    """
    target_platform = platform if platform is not None else sys.platform
    creationflags = kwargs.pop("creationflags", 0)
    if not breakaway_from_job:
        creationflags = int(creationflags) & ~WIN32_CREATE_BREAKAWAY_FROM_JOB
    startupinfo = kwargs.pop("startupinfo", None)
    spawn_kwargs = headless_popen_kwargs(
        creationflags=creationflags,
        daemon=True,
        breakaway_from_job=breakaway_from_job,
        platform=platform,
        startupinfo=startupinfo,
    )
    merged_kwargs = {**kwargs, **spawn_kwargs}
    try:
        return subprocess.Popen(
            cmd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            **merged_kwargs,
        )
    except OSError as exc:
        is_access_denied = isinstance(exc, PermissionError) or (
            getattr(exc, "winerror", None) == _WIN32_ERROR_ACCESS_DENIED
        )
        if target_platform == "win32" and breakaway_from_job and is_access_denied:
            fallback_flags = int(creationflags) & ~WIN32_CREATE_BREAKAWAY_FROM_JOB
            fallback_spawn = headless_popen_kwargs(
                creationflags=fallback_flags,
                daemon=True,
                breakaway_from_job=False,
                platform=platform,
                startupinfo=startupinfo,
            )
            fallback_kwargs = {**kwargs, **fallback_spawn}
            return subprocess.Popen(
                cmd,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                **fallback_kwargs,
            )
        raise


def _extract_flag_signals(node: ast.AST) -> tuple[bool, bool, bool]:
    """Return ``(has_no_window, has_conflicting, has_process_group)`` for an AST expr.

    Skips operands inside bitwise-invert (``~``) expressions so negated masks
    such as ``flags & ~subprocess.CREATE_NO_WINDOW`` are never treated as
    enabling ``CREATE_NO_WINDOW``.
    """
    has_no_window = False
    has_conflicting = False
    has_process_group = False

    def _visit(sub: ast.AST) -> None:
        nonlocal has_no_window, has_conflicting, has_process_group
        if isinstance(sub, ast.UnaryOp) and isinstance(sub.op, ast.Invert):
            return
        if isinstance(sub, ast.Name):
            if sub.id in _NO_WINDOW_NAMES:
                has_no_window = True
            elif sub.id in _CONFLICTING_FLAG_NAMES:
                has_conflicting = True
            elif sub.id in _PROCESS_GROUP_NAMES:
                has_process_group = True
            return
        if isinstance(sub, ast.Attribute):
            if sub.attr in _NO_WINDOW_NAMES:
                has_no_window = True
            elif sub.attr in _CONFLICTING_FLAG_NAMES:
                has_conflicting = True
            elif sub.attr in _PROCESS_GROUP_NAMES:
                has_process_group = True
            return
        if isinstance(sub, ast.Constant) and isinstance(sub.value, int) and not isinstance(sub.value, bool):
            val = sub.value
            if val & WIN32_CREATE_NO_WINDOW:
                has_no_window = True
            if val & (WIN32_CREATE_NEW_CONSOLE | WIN32_DETACHED_PROCESS):
                has_conflicting = True
            if val & WIN32_CREATE_NEW_PROCESS_GROUP:
                has_process_group = True
            return
        if isinstance(sub, ast.Call):
            func_name = _call_tail_name(sub.func)
            if func_name == "getattr" and len(sub.args) >= 2:
                attr_arg = sub.args[1]
                if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str):
                    if attr_arg.value in _NO_WINDOW_NAMES:
                        has_no_window = True
                    elif attr_arg.value in _CONFLICTING_FLAG_NAMES:
                        has_conflicting = True
                    elif attr_arg.value in _PROCESS_GROUP_NAMES:
                        has_process_group = True
        for child in ast.iter_child_nodes(sub):
            _visit(child)

    _visit(node)
    return has_no_window, has_conflicting, has_process_group


def _call_tail_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_devnull_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Name) and node.id == "DEVNULL":
        return True
    if isinstance(node, ast.Attribute) and node.attr == "DEVNULL":
        return True
    return False


def _is_truthy_const(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _has_guarded_helper_unpack(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg is None and isinstance(kw.value, ast.Call):
            helper_name = _call_tail_name(kw.value.func)
            if helper_name in _GUARDED_HELPER_NAMES:
                return True
    return False


def _collect_subprocess_imports(tree: ast.AST) -> tuple[set[str], dict[str, str]]:
    """Return ``(subprocess_module_aliases, direct_symbol_aliases)``."""
    mod_aliases: set[str] = {"subprocess"}
    direct_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    mod_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for alias in node.names:
                if alias.name in ("Popen", "run"):
                    direct_aliases[alias.asname or alias.name] = alias.name
    return mod_aliases, direct_aliases


def _classify_subprocess_call(
    call: ast.Call,
    mod_aliases: set[str],
    direct_aliases: dict[str, str],
) -> str | None:
    """Return canonical call name (``subprocess.Popen`` / ``subprocess.run``) or None."""
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in mod_aliases and func.attr in ("Popen", "run"):
            return f"subprocess.{func.attr}"
    elif isinstance(func, ast.Name) and func.id in direct_aliases:
        return f"subprocess.{direct_aliases[func.id]}"
    return None


def _scan_python_file(path: Path, repo_root: Path) -> list[dict[str, Any]]:
    try:
        source = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return []

    lines = source.splitlines()
    mod_aliases, direct_aliases = _collect_subprocess_imports(tree)
    rel_file = path.relative_to(repo_root).as_posix()
    findings: list[dict[str, Any]] = []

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

        guarded = _has_guarded_helper_unpack(node)
        has_no_window = False
        has_conflicting = False
        has_process_group = False
        is_daemon_like = False

        for kw in node.keywords:
            if kw.arg == "creationflags":
                nw, conf, pg = _extract_flag_signals(kw.value)
                has_no_window = has_no_window or nw
                has_conflicting = has_conflicting or conf
                has_process_group = has_process_group or pg
                if pg or conf:
                    is_daemon_like = True
            elif kw.arg == "start_new_session" and _is_truthy_const(kw.value):
                is_daemon_like = True
            elif kw.arg == "close_fds" and _is_truthy_const(kw.value):
                is_daemon_like = True
            elif kw.arg in ("stdout", "stderr") and _is_devnull_expr(kw.value):
                is_daemon_like = True

        if has_conflicting and has_no_window:
            findings.append(
                {
                    "file": rel_file,
                    "line": lineno,
                    "col": col,
                    "code": "CONFLICTING_CREATION_FLAGS",
                    "call": call_name,
                    "message": (
                        f"{call_name} combines CREATE_NEW_CONSOLE/DETACHED_PROCESS "
                        "with CREATE_NO_WINDOW; strip conflicting flags via "
                        "headless_popen_kwargs()."
                    ),
                    "severity": "error",
                }
            )
            continue

        if has_conflicting and not guarded:
            findings.append(
                {
                    "file": rel_file,
                    "line": lineno,
                    "col": col,
                    "code": "UNSAFE_DETACHED_FLAG",
                    "call": call_name,
                    "message": (
                        f"{call_name} uses CREATE_NEW_CONSOLE or DETACHED_PROCESS "
                        "without a guarded headless spawn helper."
                    ),
                    "severity": "error",
                }
            )
            continue

        if (
            call_name == "subprocess.Popen"
            and is_daemon_like
            and not guarded
            and not has_no_window
        ):
            findings.append(
                {
                    "file": rel_file,
                    "line": lineno,
                    "col": col,
                    "code": "MISSING_CREATE_NO_WINDOW",
                    "call": call_name,
                    "message": (
                        "Daemon/background subprocess.Popen call is missing "
                        "CREATE_NO_WINDOW or a guarded headless helper."
                    ),
                    "severity": "warning",
                }
            )

    return findings


def _iter_python_files(
    repo_root: Path,
    include_dirs: tuple[str, ...] | None,
) -> list[Path]:
    skip_dirs = set(_DEFAULT_SKIP_DIRS)
    roots: list[Path] = []
    if include_dirs is not None:
        if "tests" in include_dirs:
            skip_dirs.discard("tests")
        for rel in include_dirs:
            candidate = repo_root / rel
            if candidate.exists():
                roots.append(candidate)
    else:
        roots.append(repo_root)

    files: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if root.is_file() and root.suffix == ".py":
            resolved = root.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(root)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
            for fname in sorted(filenames):
                if not fname.endswith(".py"):
                    continue
                fpath = Path(dirpath) / fname
                resolved = fpath.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(fpath)
    return files


def audit_windows_console_popups(
    repo_root: Path | str,
    *,
    include_dirs: tuple[str, ...] | None = None,
    ops_dir: Path | str | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Audit Python source files for unguarded Windows console-popup spawns."""
    root_path = Path(repo_root).resolve()
    py_files = _iter_python_files(root_path, include_dirs)

    findings: list[dict[str, Any]] = []
    for fpath in py_files:
        findings.extend(_scan_python_file(fpath, root_path))

    findings.sort(key=lambda item: (item["file"], item["line"], item["col"], item["code"]))
    findings_count = len(findings)
    passed = findings_count == 0

    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": "fractalpus.infra.win_headless_spawn.audit",
        "activation_mechanism": "audit_windows_console_popups",
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": True,
            "before": "unaudited",
            "after": "passed" if passed else f"findings:{findings_count}",
            "receipt_id": f"headless_audit:{len(py_files)}:{findings_count}",
        },
    }

    eff_ops = ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    if emit_ledger and eff_ops:
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            record_organ_activation(
                _ORGAN_ID,
                phase="infra:headless_audit",
                invoked=True,
                effective=True,
                provenance="live_execution",
                decision_contract=decision_contract,
                decision_effect=decision_effect,
                detail={
                    "repo_root": str(root_path),
                    "scanned_files": len(py_files),
                    "findings_count": findings_count,
                    "passed": passed,
                },
                ops_dir=eff_ops,
            )
        except Exception:
            pass

    return {
        "schema_version": "1.0",
        "repo_root": str(root_path),
        "scanned_files": len(py_files),
        "findings_count": findings_count,
        "findings": findings,
        "passed": passed,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }
