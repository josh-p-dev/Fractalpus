"""Permanent AST gate, helper contract, and behavioral smoke tests for silent Windows subprocesses."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

WIN32_CREATE_NO_WINDOW = 0x08000000
WIN32_DETACHED_PROCESS = 0x00000008
WIN32_CREATE_NEW_PROCESS_GROUP = 0x00000200
WIN32_CREATE_BREAKAWAY_FROM_JOB = 0x01000000

SCOPE_TARGETS: tuple[str, ...] = (
    "fractalpus/autopilot/",
    "fractalpus/hook_isolation_canary.py",
    "fractalpus/bus/",
    "fractalpus/bus_cells/",
    "fractalpus/comms/",
    "fractalpus/native_cutover/",
    "fractalpus/consolidation/sleep_engine.py",
    "fractalpus/worktree_ops.py",
    "fractalpus/supervisor/",
    "fractalpus/board_cells/",
    "fractalpus/vitals/",
    "fractalpus/doctor.py",
    "fractalpus/capability_discovery.py",
    "fractalpus/smartscripts/",
    "scripts/invoke_astra_portable.py",
)

_SUBPROCESS_CALL_NAMES = frozenset({"run", "Popen", "call", "check_call", "check_output"})
_ASYNCIO_SUBPROCESS_NAMES = frozenset({"create_subprocess_exec", "create_subprocess_shell"})
_SILENT_HELPER_NAMES = frozenset({
    "windows_silent_subprocess_kwargs",
    "_windows_silent_subprocess_kwargs",
    "_silent_subprocess_kwargs",
})


# ---------------------------------------------------------------------------
# AST Gate implementation
# ---------------------------------------------------------------------------


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else None
    return None


def _contains_name_matching(node: ast.AST, predicate: Any) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and predicate(child.id):
            return True
        if isinstance(child, ast.Attribute) and predicate(child.attr):
            return True
    return False


def _references_no_window(node: ast.AST, silent_consts: set[str]) -> bool:
    return _contains_name_matching(
        node,
        lambda ident: (
            "CREATE_NO_WINDOW" in ident
            or ident in silent_consts
            or ident in _SILENT_HELPER_NAMES
        ),
    )


def _calls_silent_helper(node: ast.AST, silent_helpers: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            fn_name = _dotted_name(child.func)
            if fn_name is not None:
                leaf = fn_name.split(".")[-1]
                if leaf in silent_helpers:
                    return True
    return False


def _collect_bitor_leaves(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _collect_bitor_leaves(node.left) + _collect_bitor_leaves(node.right)
    return [node]


def _is_win32_platform_test(test: ast.AST) -> bool:
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    left = _dotted_name(test.left)
    right = test.comparators[0]
    if left not in {"target_platform", "platform", "sys.platform"}:
        return False
    return isinstance(right, ast.Constant) and right.value == "win32"


def _is_non_win32_branch_call(
    call: ast.Call,
    ancestors: list[ast.AST],
    rel_path: str,
) -> bool:
    """Allow explicit non-win32 ``start_new_session=True, creationflags=0`` in daemon_supervisor."""
    if not rel_path.endswith("daemon_supervisor.py"):
        return False
    has_start_new_session = any(
        kw.arg == "start_new_session"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value is True
        for kw in call.keywords
    )
    has_zero_flags = any(
        kw.arg == "creationflags"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value == 0
        for kw in call.keywords
    )
    if not (has_start_new_session and has_zero_flags):
        return False

    # Must be inside the non-win32 path after an explicit ``if <platform> == "win32":`` guard.
    for idx, node in enumerate(ancestors):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_spawn_background_daemon":
            func_body = node.body
            # Direct else branch of ``if target_platform == "win32":``
            for anc in ancestors[idx + 1 :]:
                if isinstance(anc, ast.If) and _is_win32_platform_test(anc.test):
                    if any(call in list(ast.walk(stmt)) for stmt in anc.orelse):
                        return True
            # Early-return win32 guard pattern: preceding ``if target_platform == "win32": return ...``
            for stmt in func_body:
                if isinstance(stmt, ast.If) and _is_win32_platform_test(stmt.test):
                    if stmt.lineno < call.lineno and not any(
                        call in list(ast.walk(s)) for s in stmt.body
                    ):
                        return True
    return False


def _collect_silent_helpers(tree: ast.AST) -> set[str]:
    helpers = set(_SILENT_HELPER_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in _SILENT_HELPER_NAMES:
                helpers.add(node.name)
            elif any(
                isinstance(sub, ast.Constant) and sub.value == "CREATE_NO_WINDOW"
                for sub in ast.walk(node)
            ) or _contains_name_matching(
                node,
                lambda ident: ident in _SILENT_HELPER_NAMES or "CREATE_NO_WINDOW" in ident,
            ):
                if "silent" in node.name and "kwargs" in node.name:
                    helpers.add(node.name)
    return helpers


def _collect_silent_constants(tree: ast.AST) -> set[str]:
    consts: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            rhs = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            targets = [node.target.id]
            rhs = node.value
        else:
            continue
        if _contains_name_matching(
            rhs,
            lambda ident: "CREATE_NO_WINDOW" in ident or ident in _SILENT_HELPER_NAMES,
        ) or any(isinstance(sub, ast.Constant) and sub.value == "CREATE_NO_WINDOW" for sub in ast.walk(rhs)):
            consts.update(targets)
    return consts


def _collect_silent_vars_in_scope(
    scope: ast.AST,
    silent_helpers: set[str],
    silent_consts: set[str],
) -> set[str]:
    """Return variable names populated by silent helper calls or ``.update(...)`` in ``scope``."""
    silent_vars: set[str] = set()

    def _is_silent_expr(expr: ast.AST) -> bool:
        if _calls_silent_helper(expr, silent_helpers):
            return True
        if isinstance(expr, ast.Dict):
            for k, v in zip(expr.keys, expr.values):
                if k is None and _is_silent_expr(v):
                    return True
                if (
                    isinstance(k, ast.Constant)
                    and k.value == "creationflags"
                    and _references_no_window(v, silent_consts)
                ):
                    return True
        return False

    # Fixed-point pass so ``a = windows_silent_subprocess_kwargs(); b = dict(a)`` works cleanly.
    changed = True
    while changed:
        changed = False
        for node in ast.walk(scope):
            if isinstance(node, ast.Assign):
                if _is_silent_expr(node.value) or (
                    isinstance(node.value, ast.Name) and node.value.id in silent_vars
                ):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in silent_vars:
                            silent_vars.add(target.id)
                            changed = True
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                if _is_silent_expr(node.value) or (
                    isinstance(node.value, ast.Name) and node.value.id in silent_vars
                ):
                    if node.target.id not in silent_vars:
                        silent_vars.add(node.target.id)
                        changed = True
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                # kw.update(windows_silent_subprocess_kwargs(...))
                if node.func.attr == "update" and isinstance(node.func.value, ast.Name):
                    if any(
                        _is_silent_expr(arg)
                        or (isinstance(arg, ast.Name) and arg.id in silent_vars)
                        for arg in node.args
                    ) or any(
                        kw.arg == "creationflags" and _references_no_window(kw.value, silent_consts)
                        for kw in node.keywords
                    ):
                        if node.func.value.id not in silent_vars:
                            silent_vars.add(node.func.value.id)
                            changed = True
            elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
                # kw["creationflags"] = ...
                if (
                    isinstance(node.slice, ast.Constant)
                    and node.slice.value == "creationflags"
                    and isinstance(node.ctx, ast.Store)
                ):
                    # Checked by matching Assign nodes below.
                    pass
        for node in ast.walk(scope):
            if isinstance(node, ast.Assign) and _references_no_window(node.value, silent_consts):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Name)
                        and isinstance(target.slice, ast.Constant)
                        and target.slice.value == "creationflags"
                        and target.value.id not in silent_vars
                    ):
                        silent_vars.add(target.value.id)
                        changed = True
    return silent_vars


def _call_has_silent_kwargs(
    call: ast.Call,
    silent_helpers: set[str],
    silent_consts: set[str],
    silent_vars: set[str],
) -> bool:
    for kw in call.keywords:
        if kw.arg == "creationflags":
            if _references_no_window(kw.value, silent_consts):
                return True
        elif kw.arg is None:
            # **kwargs unpacking
            val = kw.value
            if _calls_silent_helper(val, silent_helpers):
                return True
            if isinstance(val, ast.Name) and val.id in silent_vars:
                return True
            if isinstance(val, ast.Dict):
                for k, v in zip(val.keys, val.values):
                    if k is None:
                        if _calls_silent_helper(v, silent_helpers):
                            return True
                        if isinstance(v, ast.Name) and v.id in silent_vars:
                            return True
                    elif (
                        isinstance(k, ast.Constant)
                        and k.value == "creationflags"
                        and _references_no_window(v, silent_consts)
                    ):
                        return True
    return False


def scan_source_for_subprocess_violations(source: str, *, rel_path: str = "<snippet>") -> list[str]:
    """Return a list of human-readable AST gate violations for a Python source string."""
    tree = ast.parse(source, filename=rel_path)
    violations: list[str] = []
    silent_helpers = _collect_silent_helpers(tree)
    silent_consts = _collect_silent_constants(tree)

    # 1. Check for DETACHED_PROCESS | CREATE_NO_WINDOW anywhere (including nested BitOr chains).
    reported_bitor_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            leaves = _collect_bitor_leaves(node)
            leaf_names: set[str] = set()
            for leaf in leaves:
                if isinstance(leaf, ast.Name):
                    leaf_names.add(leaf.id)
                elif isinstance(leaf, ast.Attribute):
                    leaf_names.add(leaf.attr)
            has_detached = any("DETACHED_PROCESS" in n for n in leaf_names)
            has_no_window = any("CREATE_NO_WINDOW" in n for n in leaf_names)
            if has_detached and has_no_window and node.lineno not in reported_bitor_lines:
                reported_bitor_lines.add(node.lineno)
                violations.append(
                    f"{rel_path}:{node.lineno}: combines DETACHED_PROCESS and CREATE_NO_WINDOW in bitwise OR"
                )

    # 2. Walk with ancestor stack to inspect all subprocess / os / asyncio calls in scope.
    def _walk(node: ast.AST, ancestors: list[ast.AST], scope_vars: set[str]) -> None:
        current_vars = scope_vars
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            local_vars = _collect_silent_vars_in_scope(node, silent_helpers, silent_consts)
            current_vars = scope_vars | local_vars

        if isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)
            if dotted in {"os.system", "os.popen"}:
                violations.append(f"{rel_path}:{node.lineno}: forbidden {dotted}(...) call")
            elif dotted is not None:
                parts = dotted.split(".")
                if len(parts) == 2 and parts[0] == "asyncio" and parts[1] in _ASYNCIO_SUBPROCESS_NAMES:
                    if not _call_has_silent_kwargs(node, silent_helpers, silent_consts, current_vars):
                        violations.append(
                            f"{rel_path}:{node.lineno}: {dotted}(...) missing silent creationflags / windows_silent_subprocess_kwargs"
                        )
                elif len(parts) == 2 and parts[0] == "subprocess" and parts[1] in _SUBPROCESS_CALL_NAMES:
                    if not _call_has_silent_kwargs(
                        node, silent_helpers, silent_consts, current_vars
                    ) and not _is_non_win32_branch_call(node, ancestors, rel_path):
                        violations.append(
                            f"{rel_path}:{node.lineno}: {dotted}(...) missing silent creationflags / windows_silent_subprocess_kwargs"
                        )

        ancestors.append(node)
        for child in ast.iter_child_nodes(node):
            _walk(child, ancestors, current_vars)
        ancestors.pop()

    _walk(tree, [], set())
    return violations


def _collect_scoped_py_files() -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for target in SCOPE_TARGETS:
        path = REPO_ROOT / target
        assert path.exists(), f"Missing scope target: {target}"
        if path.is_dir():
            for py_file in sorted(path.rglob("*.py")):
                resolved = py_file.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(py_file)
        else:
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(path)
    return files


# ---------------------------------------------------------------------------
# 1. Permanent AST Gate + Self-Test
# ---------------------------------------------------------------------------


def test_ast_gate_scoped_files_have_no_popup_subprocesses() -> None:
    files = _collect_scoped_py_files()
    assert files, "Expected at least one Python file in scope"

    violations: list[str] = []
    for py_file in files:
        rel_path = py_file.relative_to(REPO_ROOT).as_posix()
        source = py_file.read_text(encoding="utf-8")
        violations.extend(scan_source_for_subprocess_violations(source, rel_path=rel_path))

    assert not violations, "Windows no-popup subprocess AST gate violations:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    "label,snippet,expected_substr",
    [
        ("bare_subprocess_run", 'import subprocess\nsubprocess.run(["echo", "hi"])\n', "subprocess.run"),
        ("os_system", 'import os\nos.system("echo hi")\n', "os.system"),
        ("os_popen", 'import os\nos.popen("echo hi")\n', "os.popen"),
        ("bitor_pair", "flags = DETACHED_PROCESS | CREATE_NO_WINDOW\n", "DETACHED_PROCESS and CREATE_NO_WINDOW"),
        (
            "bitor_chain",
            "flags = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW\n",
            "DETACHED_PROCESS and CREATE_NO_WINDOW",
        ),
    ],
)
def test_ast_gate_self_test_catches_bad_snippets(
    label: str,
    snippet: str,
    expected_substr: str,
) -> None:
    violations = scan_source_for_subprocess_violations(snippet, rel_path=f"{label}.py")
    assert violations, f"AST gate failed to catch synthetic bad snippet: {label}"
    assert any(expected_substr in v for v in violations), violations


@pytest.mark.parametrize(
    "label,snippet",
    [
        (
            "unpack_helper",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "subprocess.run(['echo', 'hi'], **windows_silent_subprocess_kwargs())\n",
        ),
        (
            "dict_update_helper",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd):\n"
            "    kw = {'capture_output': True}\n"
            "    kw.update(windows_silent_subprocess_kwargs())\n"
            "    return subprocess.run(cmd, **kw)\n",
        ),
        (
            "explicit_create_no_window",
            "import subprocess\n"
            "subprocess.run(['echo', 'hi'], creationflags=subprocess.CREATE_NO_WINDOW)\n",
        ),
        (
            "merged_dict_unpack",
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def f(cmd, run_kwargs):\n"
            "    return subprocess.run(cmd, **{**run_kwargs, **windows_silent_subprocess_kwargs()})\n",
        ),
    ],
)
def test_ast_gate_self_test_accepts_valid_snippets(label: str, snippet: str) -> None:
    violations = scan_source_for_subprocess_violations(snippet, rel_path=f"{label}.py")
    assert not violations, f"AST gate rejected valid snippet {label}: {violations}"


# ---------------------------------------------------------------------------
# 2. Helper Contract Tests (fractalpus/subprocess_utils.py)
# ---------------------------------------------------------------------------


def test_subprocess_utils_is_pure_stdlib() -> None:
    utils_path = REPO_ROOT / "fractalpus" / "subprocess_utils.py"
    assert utils_path.is_file(), "Missing fractalpus/subprocess_utils.py"
    tree = ast.parse(utils_path.read_text(encoding="utf-8"), filename=str(utils_path))

    non_stdlib: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in sys.stdlib_module_names and top != "__future__":
                    non_stdlib.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                non_stdlib.append(f"line {node.lineno}: relative import {node.module}")
                continue
            top = (node.module or "").split(".")[0]
            if top not in sys.stdlib_module_names and top != "__future__":
                non_stdlib.append(f"line {node.lineno}: from {node.module} import ...")

    assert not non_stdlib, "fractalpus/subprocess_utils.py must be pure stdlib:\n" + "\n".join(non_stdlib)


def test_windows_silent_subprocess_kwargs_win32_contract() -> None:
    from fractalpus.subprocess_utils import (
        WIN32_CREATE_NO_WINDOW as HELPER_NO_WINDOW,
        WIN32_DETACHED_PROCESS as HELPER_DETACHED,
        windows_silent_subprocess_kwargs,
    )

    assert HELPER_NO_WINDOW == WIN32_CREATE_NO_WINDOW
    assert HELPER_DETACHED == WIN32_DETACHED_PROCESS

    kw_default = windows_silent_subprocess_kwargs(platform="win32")
    assert kw_default["creationflags"] == WIN32_CREATE_NO_WINDOW

    raw_flags = (
        WIN32_DETACHED_PROCESS
        | WIN32_CREATE_NEW_PROCESS_GROUP
        | WIN32_CREATE_BREAKAWAY_FROM_JOB
    )
    kw_stripped = windows_silent_subprocess_kwargs(creationflags=raw_flags, platform="win32")
    flags = kw_stripped["creationflags"]
    assert (flags & WIN32_DETACHED_PROCESS) == 0
    assert (flags & WIN32_CREATE_NO_WINDOW) != 0
    assert (flags & WIN32_CREATE_NEW_PROCESS_GROUP) != 0
    assert (flags & WIN32_CREATE_BREAKAWAY_FROM_JOB) != 0

    if hasattr(subprocess, "STARTUPINFO"):
        si = kw_stripped.get("startupinfo")
        assert si is not None
        assert bool(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
        assert si.wShowWindow == subprocess.SW_HIDE


def test_windows_silent_subprocess_kwargs_non_win32_contract() -> None:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    assert windows_silent_subprocess_kwargs(0, platform="linux") == {}
    assert windows_silent_subprocess_kwargs(4, platform="linux") == {"creationflags": 4}


def _load_invoke_astra_portable(
    module_name: str = "_invoke_astra_portable_test",
) -> Any:
    script_path = REPO_ROOT / "scripts" / "invoke_astra_portable.py"
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_invoke_astra_portable_standalone_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # Block fractalpus.subprocess_utils to force the standalone fallback path.
    monkeypatch.setitem(sys.modules, "fractalpus.subprocess_utils", None)
    mod_name = "_invoke_astra_portable_standalone_test"
    try:
        mod = _load_invoke_astra_portable(module_name=mod_name)
        helper = getattr(mod, "windows_silent_subprocess_kwargs", None)
        assert callable(helper), (
            "scripts/invoke_astra_portable.py must define standalone fallback "
            "windows_silent_subprocess_kwargs"
        )

        raw = WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_PROCESS_GROUP
        kw_win = helper(creationflags=raw, platform="win32")
        flags = kw_win["creationflags"]
        assert (flags & WIN32_DETACHED_PROCESS) == 0
        assert (flags & WIN32_CREATE_NO_WINDOW) != 0
        assert (flags & WIN32_CREATE_NEW_PROCESS_GROUP) != 0
        if hasattr(subprocess, "STARTUPINFO"):
            si = kw_win.get("startupinfo")
            assert si is not None
            assert bool(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
            assert si.wShowWindow == subprocess.SW_HIDE

        assert helper(0, platform="linux") == {}
        assert helper(4, platform="linux") == {"creationflags": 4}
    finally:
        sys.modules.pop(mod_name, None)


# ---------------------------------------------------------------------------
# 3. Behavioral Smoke Tests (mocking subprocess.run / subprocess.Popen)
# ---------------------------------------------------------------------------


def _assert_no_popup_win32(kwargs: dict[str, Any], *, require_group: bool = False) -> None:
    flags = int(kwargs.get("creationflags", 0))
    assert (flags & WIN32_CREATE_NO_WINDOW) != 0, f"Missing CREATE_NO_WINDOW in {kwargs!r}"
    assert (flags & WIN32_DETACHED_PROCESS) == 0, f"DETACHED_PROCESS must be stripped in {kwargs!r}"
    if require_group:
        assert (flags & WIN32_CREATE_NEW_PROCESS_GROUP) != 0, (
            f"Missing CREATE_NEW_PROCESS_GROUP in {kwargs!r}"
        )


def test_behavioral_hook_isolation_canary_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus import hook_isolation_canary

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")
    captured: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured.append(dict(kwargs))
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps({"decision": "allow"}).encode("utf-8"),
            stderr=b"",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = hook_isolation_canary._probe(
        "benign_command",
        "allow",
        [sys.executable, "hook.py"],
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}}},
        str(tmp_path),
        {},
    )
    assert res["ok"] is True
    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])


def test_behavioral_daemon_supervisor_win32_primary_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.autopilot import daemon_supervisor

    class _FakeProc:
        pid = 12345

        def poll(self) -> None:
            return None

    calls: list[dict[str, Any]] = []

    def fake_popen_primary(*args: Any, **kwargs: Any) -> _FakeProc:
        calls.append(dict(kwargs))
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen_primary)
    _, receipt_primary = daemon_supervisor._spawn_background_daemon(
        ["python", "daemon.py"],
        cwd=tmp_path,
        stderr_fh=None,
        platform="win32",
    )
    assert len(calls) == 1
    primary_flags = calls[0]["creationflags"]
    assert primary_flags == (
        WIN32_CREATE_NO_WINDOW | WIN32_CREATE_NEW_PROCESS_GROUP | WIN32_CREATE_BREAKAWAY_FROM_JOB
    )
    assert (primary_flags & WIN32_DETACHED_PROCESS) == 0
    assert receipt_primary["creationflags"] == primary_flags

    calls.clear()

    def fake_popen_fallback(*args: Any, **kwargs: Any) -> _FakeProc:
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise PermissionError(13, "Access is denied")
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen_fallback)
    _, receipt_fallback = daemon_supervisor._spawn_background_daemon(
        ["python", "daemon.py"],
        cwd=tmp_path,
        stderr_fh=None,
        platform="win32",
    )
    assert len(calls) == 2
    fallback_flags = calls[1]["creationflags"]
    assert fallback_flags == (WIN32_CREATE_NO_WINDOW | WIN32_CREATE_NEW_PROCESS_GROUP)
    assert (fallback_flags & WIN32_DETACHED_PROCESS) == 0
    assert receipt_fallback["breakaway_fallback_used"] is True
    assert receipt_fallback["creationflags"] == fallback_flags


def test_behavioral_phase4_shared_run_cmd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.autopilot.phase4_cells import _shared

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")
    captured: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(dict(kwargs))
        return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc, out, err = _shared._run_cmd(["git", "status"], tmp_path)
    assert (rc, out, err) == (0, "ok", "")
    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])


def test_behavioral_worktree_pool_run_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.bus import worktree_pool

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")
    captured: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(dict(kwargs))
        return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="clean", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc, out, err = worktree_pool._run_command(["git", "status"])
    assert (rc, out, err) == (0, "clean", "")
    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])


def test_behavioral_federation_send_via_mcp_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.comms import federation

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")
    captured: list[dict[str, Any]] = []

    class _FakePipePopen:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.append(dict(kwargs))
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode("utf-8")
                + b"\n"
                + json.dumps({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]},
                }).encode("utf-8")
                + b"\n"
            )
            self.stderr = io.BytesIO(b"")

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            return None

    monkeypatch.setattr(subprocess, "Popen", _FakePipePopen)
    res = federation.send_via_mcp_stdio(
        ["python", "-m", "fake_mcp"],
        tool_name="ping",
        arguments={"hello": "world"},
    )
    assert res["ok"] is True
    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])


def test_behavioral_invoke_astra_portable_git_and_popen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_name = "_invoke_astra_portable_behavioral_test"
    try:
        mod = _load_invoke_astra_portable(module_name=mod_name)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(os, "name", "nt")

        (tmp_path / ".git").mkdir()
        fake_codex = tmp_path / "codex.exe"
        fake_codex.write_bytes(b"")

        run_captured: list[dict[str, Any]] = []

        def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            run_captured.append(dict(kwargs))
            return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        mod._collect_git_diff(tmp_path)
        assert run_captured, "Expected _collect_git_diff to invoke subprocess.run"
        for kw in run_captured:
            _assert_no_popup_win32(kw)

        popen_captured: list[dict[str, Any]] = []

        class _FakeCodexPopen:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                popen_captured.append(dict(kwargs))
                self.pid = 23456
                self.returncode = 0

            def poll(self) -> int:
                return 0

            def communicate(
                self, input: bytes | None = None, timeout: float | None = None
            ) -> tuple[bytes, bytes]:
                return b"ok\n", b""

        monkeypatch.setattr(subprocess, "Popen", _FakeCodexPopen)
        rc = mod.main([
            "--codex-exe",
            str(fake_codex),
            "--cwd",
            str(tmp_path),
            "--policy-root",
            str(REPO_ROOT),
            "--prompt",
            "Inspect README.md",
            "--no-worktree",
        ])
        assert rc == 0
        assert len(popen_captured) == 1
        _assert_no_popup_win32(popen_captured[0], require_group=True)
    finally:
        sys.modules.pop(mod_name, None)


def test_behavioral_native_cutover_dispatcher_hook_canary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")

    shim_dir = tmp_path / "hooks"
    shim_dir.mkdir(parents=True)
    (shim_dir / "native_hook_shim.py").write_text("# shim\n", encoding="utf-8")
    fake_exe = tmp_path / "native.exe"
    fake_exe.write_bytes(b"")

    captured: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured.append(dict(kwargs))
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps({"decision": "allow"}).encode("utf-8"),
            stderr=b"",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    dispatcher = NativeHotPathDispatcher(repo_root=tmp_path)
    dispatcher._run_hook_canary(fake_exe, "0" * 64, timeout_s=5.0)

    assert len(captured) == 1
    _assert_no_popup_win32(captured[0])
