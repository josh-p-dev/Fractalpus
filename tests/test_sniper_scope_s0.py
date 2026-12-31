"""Behavioral and parity tests for sniper_scope_s0 and its Python bridge."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.bus_cells import native_sniper_scope_bridge as bridge
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def test_normalize_path_posix_and_windows_separators() -> None:
    res = bridge.normalize_path(".\\src\\\\bus\\main.py", prefer_native=False)
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["normalized"] == "src/bus/main.py"
    assert res["backend"] == "python_fallback"


def test_normalize_path_strips_leading_dot_slash_and_worktree_prefix() -> None:
    root = "/worktrees/pb8-1"
    res = bridge.normalize_path(
        "/worktrees/pb8-1/fractalpus/bus_cells/a.py",
        worktree_root=root,
        prefer_native=False,
    )
    assert res["valid"] is True
    assert res["normalized"] == "fractalpus/bus_cells/a.py"


def test_normalize_path_rejects_traversal_and_absolute() -> None:
    trav = bridge.normalize_path("a/../../secret.txt", prefer_native=False)
    assert trav["valid"] is False
    assert trav["reason"] == "path_traversal"

    abs_p = bridge.normalize_path("/etc/passwd", prefer_native=False)
    assert abs_p["valid"] is False
    assert abs_p["reason"] == "absolute_path"

    empty_p = bridge.normalize_path("   ", prefer_native=False)
    assert empty_p["valid"] is False
    assert empty_p["reason"] == "empty_path"


def test_check_scope_allowlist_and_sensitive_denylist() -> None:
    paths = [
        "./fractalpus/a.py",
        "tests/test_a.py",
        "fractalpus/sub/b.py",
        ".env",
        "config/prod.pem",
        "../escape.py",
        "other/not_allowed.py",
    ]
    allow = ["fractalpus/*", "tests/test_a.py"]
    res = bridge.check_scope(paths, allow, prefer_native=False)
    assert res["ok"] is True
    assert res["all_allowed"] is False
    assert res["allowed"] == [
        "fractalpus/a.py",
        "tests/test_a.py",
        "fractalpus/sub/b.py",
    ]
    reasons = {entry["path"]: entry["reason"] for entry in res["rejected"]}
    assert reasons[".env"] == "denied_path"
    assert reasons["config/prod.pem"] == "denied_path"
    assert reasons["../escape.py"] == "path_traversal"
    assert reasons["other/not_allowed.py"] == "not_in_allowlist"


def test_check_scope_custom_denylist() -> None:
    res = bridge.check_scope(
        ["fractalpus/keep.py", "fractalpus/secret_mod.py"],
        ["fractalpus/**"],
        denylist=["fractalpus/secret_mod.py"],
        prefer_native=False,
    )
    assert res["all_allowed"] is False
    assert res["allowed"] == ["fractalpus/keep.py"]
    assert res["rejected"] == [{"path": "fractalpus/secret_mod.py", "reason": "denied_path"}]


def test_bridge_self_test_fallback() -> None:
    res = bridge.self_test(prefer_native=False)
    assert res["ok"] is True
    assert res["engine"] == "sniper_scope_s0"
    assert res["backend"] == "python_fallback"


def test_bridge_env_disable_forces_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_SNIPER_SCOPE_S0_DISABLE", "1")
    res = bridge.normalize_path("./fractalpus/a.py", prefer_native=True)
    assert res["backend"] == "python_fallback"


def test_native_vs_python_parity_if_available() -> None:
    binary = bridge.resolve_sniper_scope_s0_binary()
    if binary is None:
        pytest.skip("sniper_scope_s0 native binary not built in this checkout")

    py_norm = bridge.normalize_path("./fractalpus\\a.py", prefer_native=False)
    nat_norm = bridge.normalize_path(
        "./fractalpus\\a.py",
        binary_path=binary,
        prefer_native=True,
    )
    assert nat_norm["backend"] == "native_blood_s0"
    assert nat_norm["valid"] == py_norm["valid"]
    assert nat_norm["normalized"] == py_norm["normalized"]

    paths = ["./fractalpus/a.py", ".env", "../escape.py", "other/x.py"]
    allow = ["fractalpus/*"]
    py_scope = bridge.check_scope(paths, allow, prefer_native=False)
    nat_scope = bridge.check_scope(paths, allow, binary_path=binary, prefer_native=True)
    assert nat_scope["backend"] == "native_blood_s0"
    assert nat_scope["all_allowed"] == py_scope["all_allowed"]
    assert nat_scope["allowed"] == py_scope["allowed"]
    assert nat_scope["rejected"] == py_scope["rejected"]


def test_blood_cli_available_sanity() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    locator = repo_root / "fractalpus-native" / "toolchain" / "blood_locator.py"
    if not locator.is_file():
        pytest.skip("blood_locator.py missing")
    proc = subprocess.run(
        [sys.executable, "-B", str(locator), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if (proc.returncode != 0 or not proc.stdout.strip()) and shutil.which("blood") is None:
        pytest.skip("blood CLI not installed")
    assert proc.stdout.strip() or shutil.which("blood") is not None


def test_sniper_scope_cell_live_entrypoint() -> None:
    from fractalpus.bus_cells import sniper_scope_cell

    norm = sniper_scope_cell.normalize_sniper_path("./fractalpus\\bus_cells\\a.py", prefer_native=False)
    assert norm["valid"] is True
    assert norm["normalized"] == "fractalpus/bus_cells/a.py"

    scope = sniper_scope_cell.validate_sniper_paths(
        ["fractalpus/bus_cells/a.py", "../escape.py"],
        ["fractalpus/bus_cells/*"],
        prefer_native=False,
    )
    assert scope["all_allowed"] is False
    assert scope["allowed"] == ["fractalpus/bus_cells/a.py"]
    assert scope["rejected"] == [{"path": "../escape.py", "reason": "path_traversal"}]
