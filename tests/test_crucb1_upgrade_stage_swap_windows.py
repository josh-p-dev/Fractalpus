"""Adversarial falsification tests for CRUCB-1 (#10065): fast Windows stage=swap live-handle cure."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus import local_self_upgrade, plugin_recovery
from fractalpus.upgrade_cells import local_upgrade_apply


def _make_plugin_tree(root: Path, version: str, extra_files: dict[str, str] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(f'{{"name":"fractalpus","version":"{version}"}}\n', encoding="utf-8")
    (root / "hooks.json").write_text('{"hooks":{}}\n', encoding="utf-8")
    (root / "hooks").mkdir(exist_ok=True)
    (root / "hooks" / "main.py").write_text(f'VERSION = "{version}"\n', encoding="utf-8")
    if extra_files:
        for rel, content in extra_files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    return root


def _make_winerror(winerror: int, message: str = "sharing violation") -> PermissionError:
    err = PermissionError(13, message)
    err.winerror = winerror  # type: ignore[attr-defined]
    return err


def test_activate_staged_plugin_falls_back_fast_on_permission_error_preserving_ops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live = _make_plugin_tree(
        plugins_dir / "fractalpus",
        "1.0.0",
        extra_files={
            "stale.txt": "old",
            ".ops/state.db": "live-runtime-state",
        },
    )
    staged = _make_plugin_tree(
        plugins_dir.parent / ".fractalpus-plugin-state" / "staging-new",
        "2.0.0",
        extra_files={
            "new.txt": "fresh",
            ".ops/canary.db": "canary-junk",
        },
    )

    real_replace = os.replace

    def locked_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        src_p = Path(src)
        dst_p = Path(dst)
        if src_p == live or dst_p == live:
            raise _make_winerror(32, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", locked_replace)
    verify_calls: list[Path] = []

    def verify(path: Path) -> bool:
        verify_calls.append(path)
        return (path / "plugin.json").is_file() and '"2.0.0"' in (path / "plugin.json").read_text(
            encoding="utf-8"
        )

    t0 = time.perf_counter()
    strategy = plugin_recovery.activate_staged_plugin(
        staged,
        live,
        verify,
        verify_live_before_swap=False,
    )
    elapsed_s = time.perf_counter() - t0

    assert elapsed_s < 2.0
    assert strategy in ("robocopy_mirror", "incremental_sync")
    assert verify_calls == [live]
    assert '"2.0.0"' in (live / "plugin.json").read_text(encoding="utf-8")
    assert (live / "new.txt").read_text(encoding="utf-8") == "fresh"
    assert not (live / "stale.txt").exists()
    # Runtime .ops state in live is preserved and canary .ops is never copied in.
    assert (live / ".ops" / "state.db").read_text(encoding="utf-8") == "live-runtime-state"
    assert not (live / ".ops" / "canary.db").exists()
    assert not staged.exists()


def test_activate_staged_plugin_verify_live_before_swap_false_runs_single_verify(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live = _make_plugin_tree(plugins_dir / "fractalpus", "1.0.0")
    staged = _make_plugin_tree(
        plugins_dir.parent / ".fractalpus-plugin-state" / "staging-single-verify",
        "2.0.0",
    )
    verify_calls: list[Path] = []

    def verify(path: Path) -> bool:
        verify_calls.append(path)
        return True

    strategy = plugin_recovery.activate_staged_plugin(
        staged,
        live,
        verify,
        verify_live_before_swap=False,
    )
    assert strategy == "atomic_rename"
    assert verify_calls == [live]
    assert '"2.0.0"' in (live / "plugin.json").read_text(encoding="utf-8")


def test_robocopy_mirror_rc_ge_8_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _make_plugin_tree(tmp_path / "src", "2.0.0")
    dst = _make_plugin_tree(tmp_path / "dst", "1.0.0")

    monkeypatch.setattr(plugin_recovery.os, "name", "nt")
    monkeypatch.setattr(shutil, "which", lambda name: "robocopy" if name == "robocopy" else None)

    def failing_robocopy(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "robocopy"
        assert "/MIR" in cmd
        assert "/XJ" in cmd
        assert "/R:1" in cmd
        assert "/W:0" in cmd
        assert "/XD" in cmd
        assert ".ops" in cmd
        return subprocess.CompletedProcess(args=cmd, returncode=8, stdout="ERROR 5: Access denied", stderr="")

    monkeypatch.setattr(subprocess, "run", failing_robocopy)

    with pytest.raises(OSError, match=r"robocopy mirror failed \(rc=8\)"):
        plugin_recovery.mirror_tree_in_place(src, dst, exclude_dirs=(".ops",))


def test_activate_staged_plugin_mirror_rc_ge_8_fails_closed_on_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live = _make_plugin_tree(plugins_dir / "fractalpus", "1.0.0")
    staged = _make_plugin_tree(
        plugins_dir.parent / ".fractalpus-plugin-state" / "staging-fail",
        "2.0.0",
    )

    def always_denied(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise PermissionError(13, "Access is denied")

    call_count = 0

    def robocopy_fail(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal call_count
        call_count += 1
        # Allow snapshot (call 1) and fail the staged->live mirror (call 2).
        rc = 1 if call_count == 1 else 16
        return subprocess.CompletedProcess(args=cmd, returncode=rc, stdout="fatal error", stderr="")

    monkeypatch.setattr(os, "replace", always_denied)
    monkeypatch.setattr(plugin_recovery.os, "name", "nt")
    monkeypatch.setattr(shutil, "which", lambda name: "robocopy" if name == "robocopy" else None)
    monkeypatch.setattr(subprocess, "run", robocopy_fail)

    with pytest.raises(OSError, match=r"robocopy mirror failed \(rc=16\)"):
        plugin_recovery.activate_staged_plugin(
            staged,
            live,
            lambda _p: True,
            verify_live_before_swap=False,
        )


def test_activate_staged_plugin_mirror_post_verify_failure_rolls_back_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live = _make_plugin_tree(
        plugins_dir / "fractalpus",
        "1.0.0",
        extra_files={".ops/keep.db": "runtime"},
    )
    staged = _make_plugin_tree(
        plugins_dir.parent / ".fractalpus-plugin-state" / "staging-bad-verify",
        "2.0.0",
        extra_files={"broken.txt": "bad"},
    )

    real_replace = os.replace

    def locked_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src) == live or Path(dst) == live:
            raise _make_winerror(5, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", locked_replace)
    # Force incremental sync path so rollback is verified deterministically cross-OS.
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    with pytest.raises(OSError, match="post-swap hook canary failed"):
        plugin_recovery.activate_staged_plugin(
            staged,
            live,
            lambda _p: False,
            verify_live_before_swap=False,
        )

    assert '"1.0.0"' in (live / "plugin.json").read_text(encoding="utf-8")
    assert not (live / "broken.txt").exists()
    assert (live / ".ops" / "keep.db").read_text(encoding="utf-8") == "runtime"


def test_in_place_fallback_delegates_to_mirror_and_lock_released_on_success_and_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live = _make_plugin_tree(plugins_dir / "fractalpus", "1.0.0")
    staged = _make_plugin_tree(
        plugins_dir.parent / ".fractalpus-plugin-state" / "staging-fallback",
        "2.0.0",
    )

    strategy = local_upgrade_apply._activate_staged_in_place_fallback(
        staged,
        live,
        lambda p: '"2.0.0"' in (p / "plugin.json").read_text(encoding="utf-8"),
    )
    assert strategy in ("robocopy_mirror", "incremental_sync")
    assert '"2.0.0"' in (live / "plugin.json").read_text(encoding="utf-8")

    # Verify single-flight lock is released after both success and raised error.
    lock_file = plugin_recovery.plugin_state_dir(plugins_dir) / "fractalpus.self_upgrade.lock"
    with local_self_upgrade._self_upgrade_single_flight_lock(live, metadata={"version": "2.0.0"}) as (acq, _):
        assert acq is True
    assert not lock_file.exists()

    with (
        pytest.raises(OSError, match="simulated mirror failure"),
        local_self_upgrade._self_upgrade_single_flight_lock(live, metadata={"version": "2.0.0"}) as (acq, _),
        patch.object(plugin_recovery, "mirror_tree_in_place", side_effect=OSError("simulated mirror failure")),
    ):
        assert acq is True
        plugin_recovery.mirror_tree_in_place(live, live)
    assert not lock_file.exists()
