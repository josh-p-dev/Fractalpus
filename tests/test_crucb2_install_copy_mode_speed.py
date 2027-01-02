"""Adversarial falsification tests for CRUCB-2 (#10066): fast atomic staged --mode copy."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any
from unittest import mock

from fractalpus.commands.cli_cells import _install_helpers


def _build_synthetic_plugin_tree(root: Path, file_count: int = 500) -> dict[str, bytes]:
    """Create a realistic plugin tree with *file_count* files and return relative -> bytes map."""
    root.mkdir(parents=True, exist_ok=True)
    expected: dict[str, bytes] = {}

    manifest = json.dumps(
        {"name": "fractalpus", "version": "0.0.1-test"},
        indent=2,
    ).encode("utf-8")
    (root / "plugin.json").write_bytes(manifest)
    expected["plugin.json"] = manifest

    remaining = max(0, file_count - 1)
    for idx in range(remaining):
        subdir = root / f"skills/group_{idx % 20:02d}"
        subdir.mkdir(parents=True, exist_ok=True)
        rel = f"skills/group_{idx % 20:02d}/item_{idx:04d}.md"
        payload = f"# Skill item {idx}\nbody line for item {idx:04d}\n".encode()
        (root / rel).write_bytes(payload)
        expected[rel] = payload

    return expected


def _collect_tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_copy_mode_500_files_fast_and_exact(tmp_path: Path) -> None:
    """500-file staged copy completes in <3.0s without per-file os.fsync storms."""
    src = tmp_path / "src_plugin"
    dst = tmp_path / "plugins" / "fractalpus"
    expected = _build_synthetic_plugin_tree(src, file_count=500)

    real_fsync = os.fsync
    fsync_calls = 0

    def _count_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        real_fsync(fd)

    with mock.patch("os.fsync", side_effect=_count_fsync):
        t0 = time.perf_counter()
        ok, actual_mode, message = _install_helpers._install_plugin_target(
            src, dst, "copy", force=True
        )
        elapsed = time.perf_counter() - t0

    assert ok is True, message
    assert actual_mode == "copy"
    assert fsync_calls <= 5, f"expected no per-file fsync storm, got {fsync_calls} os.fsync calls"
    assert elapsed < 3.0, f"500-file copy mode took {elapsed:.3f}s (expected <3.0s)"
    assert _collect_tree_bytes(dst) == expected


def test_copy_mode_failed_validation_preserves_prior_destination(tmp_path: Path) -> None:
    """Missing plugin.json in staged source must fail closed and leave prior live install intact."""
    live_src = tmp_path / "live_src"
    dst = tmp_path / "plugins" / "fractalpus"
    live_expected = _build_synthetic_plugin_tree(live_src, file_count=10)

    ok, mode, msg = _install_helpers._install_plugin_target(live_src, dst, "copy", force=True)
    assert ok is True, msg
    assert mode == "copy"
    assert _collect_tree_bytes(dst) == live_expected

    broken_src = tmp_path / "broken_src"
    broken_src.mkdir(parents=True, exist_ok=True)
    (broken_src / "partial.txt").write_bytes(b"should never leak")

    ok2, mode2, msg2 = _install_helpers._install_plugin_target(
        broken_src, dst, "copy", force=True
    )
    assert ok2 is False
    assert mode2 == "error"
    assert "plugin.json" in msg2
    assert _collect_tree_bytes(dst) == live_expected
    assert not (dst / "partial.txt").exists()


def test_copy_mode_activation_failure_rolls_back_prior_destination(tmp_path: Path) -> None:
    """Failure during staged->dst os.rename must restore the prior destination unchanged."""
    live_src = tmp_path / "live_src"
    new_src = tmp_path / "new_src"
    dst = tmp_path / "plugins" / "fractalpus"

    live_expected = _build_synthetic_plugin_tree(live_src, file_count=8)
    _build_synthetic_plugin_tree(new_src, file_count=8)
    (new_src / "new_only.txt").write_bytes(b"new content")

    ok, _, msg = _install_helpers._install_plugin_target(live_src, dst, "copy", force=True)
    assert ok is True, msg

    real_rename = os.rename

    def _fail_staged_activation(src: Any, target: Any) -> None:
        if "staging-" in os.fspath(src) and Path(os.fspath(target)) == dst:
            raise OSError("simulated activation failure")
        real_rename(src, target)

    with mock.patch("os.rename", side_effect=_fail_staged_activation):
        ok2, mode2, msg2 = _install_helpers._install_plugin_target(
            new_src, dst, "copy", force=True
        )

    assert ok2 is False
    assert mode2 == "error"
    assert "rolled back" in msg2
    assert _collect_tree_bytes(dst) == live_expected
    assert not (dst / "new_only.txt").exists()


def test_atomic_copy_file_durable_remains_exported_and_works(tmp_path: Path) -> None:
    """Single-file durable helper remains exported in BACKWARD_COMPAT_EXPORTS and functional."""
    assert "_atomic_copy_file_durable" in _install_helpers.BACKWARD_COMPAT_EXPORTS
    src = tmp_path / "source.bin"
    dst = tmp_path / "nested" / "dest.bin"
    payload = b"durable single-file payload"
    src.write_bytes(payload)

    returned = _install_helpers._atomic_copy_file_durable(src, dst)
    assert Path(returned) == dst
    assert dst.read_bytes() == payload
