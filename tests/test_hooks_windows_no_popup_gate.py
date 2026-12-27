"""Permanent AST + behavioral regression gate for Windows CREATE_NO_WINDOW in hooks/.

Prevents regressions that flash visible Miniconda/git/native console windows on
Windows during PreToolUse, SessionStart, PreInvocation, git commit/push, and
`gh pr create`, while preserving the Rev-52 Pure-Stdlib Hook Law.
"""
from __future__ import annotations

import ast
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.hook_isolation_canary import audit_hooks_pure_stdlib

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"
_SUBPROCESS_CALL_FUNCS = frozenset({"run", "Popen", "call", "check_call", "check_output"})
_EXPECTED_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_DETACHED_PROCESS = 0x00000008


def _collect_subprocess_calls(py_file: Path) -> list[tuple[int, str, ast.Call]]:
    """Return `(lineno, func_name, call_node)` for every subprocess invocation in `py_file`."""
    tree = ast.parse(py_file.read_text(encoding="utf-8-sig"), filename=str(py_file))
    subprocess_aliases: set[str] = {"subprocess"}
    direct_funcs: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    subprocess_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for alias in node.names:
                if alias.name in _SUBPROCESS_CALL_FUNCS:
                    direct_funcs.add(alias.asname or alias.name)

    found: list[tuple[int, str, ast.Call]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in subprocess_aliases
            and func.attr in _SUBPROCESS_CALL_FUNCS
        ):
            found.append((node.lineno, f"{func.value.id}.{func.attr}", node))
        elif isinstance(func, ast.Name) and func.id in direct_funcs:
            found.append((node.lineno, func.id, node))
    return found


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_all_hooks_subprocess_calls_pass_creationflags() -> None:
    """Every subprocess.{run,Popen,call,check_call,check_output} in hooks/ must pass creationflags."""
    assert HOOKS_DIR.is_dir(), f"Missing hooks directory: {HOOKS_DIR}"
    violations: list[str] = []
    checked_calls = 0

    for py_file in sorted(HOOKS_DIR.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for lineno, func_name, call in _collect_subprocess_calls(py_file):
            checked_calls += 1
            cf_kw = next((kw for kw in call.keywords if kw.arg == "creationflags"), None)
            has_kwargs_unpack = any(kw.arg is None for kw in call.keywords)
            if cf_kw is None and not has_kwargs_unpack:
                violations.append(
                    f"{rel}:{lineno}: `{func_name}(...)` missing `creationflags` (Windows console pop-up hazard)"
                )
            elif cf_kw is not None and isinstance(cf_kw.value, ast.Constant) and cf_kw.value.value == 0:
                violations.append(
                    f"{rel}:{lineno}: `{func_name}(...)` hardcodes `creationflags=0` instead of CREATE_NO_WINDOW"
                )

    assert checked_calls >= 20, f"Expected >= 20 subprocess calls under hooks/, found {checked_calls}"
    assert not violations, "Unguarded subprocess calls in hooks/:\n" + "\n".join(violations)


def test_hooks_preserve_rev52_pure_stdlib_law() -> None:
    """No hook module may introduce eager top-level `fractalpus.*` imports."""
    violations = audit_hooks_pure_stdlib(HOOKS_DIR)
    assert not violations, "Rev-52 Pure-Stdlib Hook Law violations:\n" + "\n".join(violations)


def test_hook_win32_no_window_constant_and_runtime_creationflags(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify creationflags evaluates to CREATE_NO_WINDOW on Windows and is passed at runtime."""
    expected_flags = _EXPECTED_CREATE_NO_WINDOW if os.name == "nt" else 0
    if os.name == "nt":
        assert expected_flags == 0x08000000
        assert (expected_flags & _DETACHED_PROCESS) == 0

    # 1. Verify module-level _WIN32_NO_WINDOW constants on standalone hook modules
    for rel_path in (
        "hooks/guard_universal_safety.py",
        "hooks/pre_tool_use_dispatcher.py",
        "hooks/native_hook_shim.py",
    ):
        mod = _load_module(f"_test_no_popup_{Path(rel_path).stem}", REPO_ROOT / rel_path)
        assert getattr(mod, "_WIN32_NO_WINDOW") == expected_flags, (
            f"{rel_path}: _WIN32_NO_WINDOW={getattr(mod, '_WIN32_NO_WINDOW')!r} != {expected_flags!r}"
        )

    # 2. Behavioral check across real hook call sites via captured subprocess.run kwargs
    captured_flags: list[tuple[str, int]] = []

    def _fake_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_flags.append((str(cmd[0]) if isinstance(cmd, (list, tuple)) and cmd else str(cmd), kwargs.get("creationflags")))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    # Exercise guard_universal_safety._check_staged_commit_hygiene
    gus = _load_module("_test_no_popup_gus_rt", REPO_ROOT / "hooks/guard_universal_safety.py")
    gus._check_staged_commit_hygiene(str(tmp_path))

    # Exercise guards package call sites (impulse_gate, pr_verify_gate, portfolio_pulse)
    fake_repo = tmp_path / "repo"
    (fake_repo / ".git").mkdir(parents=True)
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from hooks.guards import impulse_gate, portfolio_pulse, pr_verify_gate

    assert impulse_gate._WIN32_NO_WINDOW == expected_flags
    assert pr_verify_gate._WIN32_NO_WINDOW == expected_flags

    impulse_gate._run_fail_closed_pre_pr_gate(fake_repo)
    pr_verify_gate._collect_git_diff_and_files(fake_repo)
    portfolio_pulse._fetch_recent_commit_lines(fake_repo)

    assert len(captured_flags) >= 4, f"Expected >= 4 runtime subprocess.run captures, got {captured_flags}"
    for exe, flags in captured_flags:
        assert flags == expected_flags, f"Call to {exe!r} passed creationflags={flags!r}, expected {expected_flags!r}"
        if isinstance(flags, int):
            assert (flags & _DETACHED_PROCESS) == 0, f"Call to {exe!r} must not combine DETACHED_PROCESS"
