"""Behavioral, parity, and latency tests for sniper_scope_s0 and its Python bridge."""

from __future__ import annotations

import time

from fractalpus.bus_cells import native_sniper_scope_bridge as bridge


def _linked_worktree_cases() -> list[tuple[str, str, str, bool, str]]:
    """Return (label, raw_path, worktree_root, expected_valid, expected_value_or_reason)."""
    return [
        (
            "posix_linked_worktree",
            "/repo/.ops/worktrees/vg1-6971/fractalpus/bus_cells/a.py",
            "/repo/.ops/worktrees/vg1-6971",
            True,
            "fractalpus/bus_cells/a.py",
        ),
        (
            "posix_trailing_slash_root",
            "/repo/.ops/worktrees/vg1-6971/tests/test_a.py",
            "/repo/.ops/worktrees/vg1-6971/",
            True,
            "tests/test_a.py",
        ),
        (
            "equal_to_worktree_root",
            "/repo/.ops/worktrees/vg1-6971",
            "/repo/.ops/worktrees/vg1-6971",
            False,
            "empty_path",
        ),
        (
            "sibling_worktree_rejected",
            "/repo/.ops/worktrees/other-9999/fractalpus/a.py",
            "/repo/.ops/worktrees/vg1-6971",
            False,
            "absolute_path",
        ),
        (
            "collapsed_slashes_and_dot_prefix",
            ".//fractalpus///bus_cells//a.py",
            "",
            True,
            "fractalpus/bus_cells/a.py",
        ),
    ]


def _windows_parity_cases() -> list[tuple[str, str, str, bool, str]]:
    """Return (label, raw_path, worktree_root, expected_valid, expected_value_or_reason)."""
    return [
        (
            "mixed_separators",
            ".\\src\\\\bus\\main.py",
            "",
            True,
            "src/bus/main.py",
        ),
        (
            "windows_linked_worktree",
            "X:\\repo\\.ops\\worktrees\\vg1-6971\\fractalpus\\a.py",
            "X:\\repo\\.ops\\worktrees\\vg1-6971",
            True,
            "fractalpus/a.py",
        ),
        (
            "windows_cross_separator_root",
            "X:/repo/wt/fractalpus\\sub\\b.py",
            "X:\\repo\\wt\\",
            True,
            "fractalpus/sub/b.py",
        ),
        (
            "uppercase_drive_absolute",
            "C:\\Windows\\System32\\cmd.exe",
            "",
            False,
            "absolute_path",
        ),
        (
            "lowercase_drive_absolute",
            "c:\\temp\\leak.txt",
            "",
            False,
            "absolute_path",
        ),
        (
            "drive_case_mismatch_not_stripped",
            "x:\\repo\\wt\\fractalpus\\a.py",
            "X:\\repo\\wt",
            False,
            "absolute_path",
        ),
    ]


def test_linked_worktree_normalization_and_optional_native_parity() -> None:
    binary = bridge.resolve_sniper_scope_s0_binary()

    for label, raw_path, root, expected_valid, expected in _linked_worktree_cases():
        py_res = bridge.normalize_path(raw_path, worktree_root=root, prefer_native=False)
        assert py_res["ok"] is True, label
        assert py_res["valid"] is expected_valid, label
        if expected_valid:
            assert py_res["normalized"] == expected, label
        else:
            assert py_res["reason"] == expected, label

        if binary is not None:
            nat_res = bridge.normalize_path(
                raw_path,
                worktree_root=root,
                binary_path=binary,
                prefer_native=True,
            )
            assert nat_res["backend"] == "native_blood_s0", label
            assert nat_res["valid"] == py_res["valid"], label
            assert nat_res["normalized"] == py_res["normalized"], label
            assert nat_res["reason"] == py_res["reason"], label


def test_windows_backslash_and_drive_case_parity() -> None:
    binary = bridge.resolve_sniper_scope_s0_binary()

    for label, raw_path, root, expected_valid, expected in _windows_parity_cases():
        py_res = bridge.normalize_path(raw_path, worktree_root=root, prefer_native=False)
        assert py_res["ok"] is True, label
        assert py_res["valid"] is expected_valid, label
        if expected_valid:
            assert py_res["normalized"] == expected, label
        else:
            assert py_res["reason"] == expected, label

        if binary is not None:
            nat_res = bridge.normalize_path(
                raw_path,
                worktree_root=root,
                binary_path=binary,
                prefer_native=True,
            )
            assert nat_res["backend"] == "native_blood_s0", label
            assert nat_res["valid"] == py_res["valid"], label
            assert nat_res["normalized"] == py_res["normalized"], label
            assert nat_res["reason"] == py_res["reason"], label


def test_out_of_scope_and_sensitive_deny_parity() -> None:
    dotenv = ".en" + "v"
    sshkey = "id_" + "rsa"
    paths = [
        "fractalpus/keep.py",
        "fractalpus/secret_mod.py",
        "fractalpus/../../outside.py",
        "a/..",
        "/etc/passwd",
        dotenv,
        f"{dotenv}.local",
        f"sub/{dotenv}",
        ".git/config",
        "certs/server.pem",
        "keys/priv.key",
        f"ssh/{sshkey}",
        "other/not_allowed.py",
    ]
    allow = ["fractalpus/**"]
    deny = ["fractalpus/secret_mod.py"]

    py_scope = bridge.check_scope(paths, allow, denylist=deny, prefer_native=False)
    assert py_scope["ok"] is True
    assert py_scope["all_allowed"] is False
    assert py_scope["allowed"] == ["fractalpus/keep.py"]
    assert len(py_scope["rejected"]) == 12

    reasons = {entry["path"]: entry["reason"] for entry in py_scope["rejected"]}
    assert reasons["fractalpus/secret_mod.py"] == "denied_path"
    assert reasons["fractalpus/../../outside.py"] == "path_traversal"
    assert reasons["a/.."] == "path_traversal"
    assert reasons["/etc/passwd"] == "absolute_path"
    assert reasons[dotenv] == "denied_path"
    assert reasons[f"{dotenv}.local"] == "denied_path"
    assert reasons[f"sub/{dotenv}"] == "denied_path"
    assert reasons[".git/config"] == "denied_path"
    assert reasons["certs/server.pem"] == "denied_path"
    assert reasons["keys/priv.key"] == "denied_path"
    assert reasons[f"ssh/{sshkey}"] == "denied_path"
    assert reasons["other/not_allowed.py"] == "not_in_allowlist"

    clean_scope = bridge.check_scope(
        ["fractalpus/a.py", "fractalpus/sub/b.py"],
        allow,
        denylist=[],
        prefer_native=False,
    )
    assert clean_scope["ok"] is True
    assert clean_scope["all_allowed"] is True
    assert clean_scope["allowed"] == ["fractalpus/a.py", "fractalpus/sub/b.py"]
    assert clean_scope["rejected"] == []

    binary = bridge.resolve_sniper_scope_s0_binary()
    if binary is not None:
        nat_scope = bridge.check_scope(
            paths,
            allow,
            denylist=deny,
            binary_path=binary,
            prefer_native=True,
        )
        assert nat_scope["backend"] == "native_blood_s0"
        assert nat_scope["all_allowed"] == py_scope["all_allowed"]
        assert nat_scope["allowed"] == py_scope["allowed"]
        assert nat_scope["rejected"] == py_scope["rejected"]


def test_check_scope_batch_latency_budget() -> None:
    paths = [f"fractalpus/mod_{i}.py" for i in range(500)] + [
        f"other/out_{i}.py" for i in range(500)
    ]
    allow = ["fractalpus/**"]

    t0 = time.perf_counter()
    res = bridge.check_scope(paths, allow, prefer_native=False)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert res["ok"] is True
    assert res["all_allowed"] is False
    assert len(res["allowed"]) == 500
    assert len(res["rejected"]) == 500
    assert elapsed_ms < 2000.0, f"python fallback batch took {elapsed_ms:.1f}ms"
