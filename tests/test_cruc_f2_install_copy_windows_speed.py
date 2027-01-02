"""Tests for CRUC-F2 (#10079): fast Windows robocopy staging for --mode copy."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from fractalpus.commands.cli_cells import _install_helpers


def _build_plugin_tree_with_debris(root: Path, file_count: int = 300) -> dict[str, bytes]:
    """Create a synthetic plugin tree plus excluded debris dirs/files."""
    root.mkdir(parents=True, exist_ok=True)
    expected: dict[str, bytes] = {}

    manifest = json.dumps({"name": "fractalpus", "version": "0.0.1-crucf2"}, indent=2).encode(
        "utf-8"
    )
    (root / "plugin.json").write_bytes(manifest)
    expected["plugin.json"] = manifest

    for idx in range(max(0, file_count - 1)):
        rel = f"scripts/mod_{idx % 12:02d}/file_{idx:04d}.py"
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = f"VALUE = {idx}\n".encode()
        target.write_bytes(payload)
        expected[rel] = payload

    # Debris directories that must be excluded at every depth.
    debris_files = [
        "__pycache__/cached.cpython-312.pyc",
        "scripts/__pycache__/nested.cpython-312.pyc",
        ".git/HEAD",
        ".git/objects/aa/bbcc",
        ".ops/state.json",
        ".pytest_cache/v/cache/nodeids",
        "scripts/stale.pyc",
        "scripts/stale.pyo",
        "~temp_dir/junk.txt",
        "fractalpus-0.0.1.tar.gz",
    ]
    for rel in debris_files:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"debris")

    return expected


def _collect_files(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_copy_mode_parity_omits_debris_and_completes_fast(tmp_path: Path) -> None:
    """Real copy-mode install preserves runtime files, omits debris, and completes in <10s."""
    src = tmp_path / "src_plugin"
    dst = tmp_path / "plugins" / "fractalpus"
    expected = _build_plugin_tree_with_debris(src, file_count=300)

    t0 = time.perf_counter()
    ok, actual_mode, message = _install_helpers._install_plugin_target(
        src, dst, "copy", force=True
    )
    elapsed = time.perf_counter() - t0

    assert ok is True, message
    assert actual_mode == "copy"
    assert elapsed < 10.0, f"copy mode took {elapsed:.3f}s (expected <10.0s)"
    assert _collect_files(dst) == expected

    for excluded in ("__pycache__", ".git", ".ops", ".pytest_cache"):
        assert not (dst / excluded).exists(), f"{excluded} must be omitted from staged copy"
    assert not (dst / "scripts" / "__pycache__").exists()
    assert not (dst / "scripts" / "stale.pyc").exists()
    assert not (dst / "fractalpus-0.0.1.tar.gz").exists()


def test_stage_copy_tree_falls_back_to_copytree_without_robocopy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When robocopy is unavailable, _stage_copy_tree falls back to shutil.copytree."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    expected = _build_plugin_tree_with_debris(src, file_count=20)

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    strategy = _install_helpers._stage_copy_tree(src, dst)

    assert strategy == "copytree"
    assert _collect_files(dst) == expected


def test_robocopy_stage_dir_flags_safe_and_rc_ge_8_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_robocopy_stage_dir uses /E /XJ /MT:16 /R:1 /W:0 (never /MIR) and raises on rc >= 8."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir(parents=True, exist_ok=True)
    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 8, stdout="", stderr="simulated copy error")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    with pytest.raises(OSError, match=r"robocopy stage copy failed \(rc=8\)"):
        _install_helpers._robocopy_stage_dir(src, dst)

    assert len(captured) == 1
    cmd = captured[0]
    assert cmd[0] == "robocopy"
    for required_flag in ("/E", "/XJ", "/MT:16", "/R:1", "/W:0", "/XD", "/XF"):
        assert required_flag in cmd, f"missing required flag {required_flag} in {cmd}"
    assert "/MIR" not in cmd
    xd_idx = cmd.index("/XD")
    xf_idx = cmd.index("/XF")
    xd_entries = set(cmd[xd_idx + 1 : xf_idx])
    for dir_name in ("__pycache__", ".git", ".ops", ".pytest_cache"):
        assert dir_name in xd_entries


@pytest.mark.skipif(os.name != "nt" or shutil.which("robocopy") is None, reason="Windows robocopy only")
def test_stage_copy_tree_uses_robocopy_on_windows(tmp_path: Path) -> None:
    """On Windows with robocopy present, _stage_copy_tree uses the robocopy fast path."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    expected = _build_plugin_tree_with_debris(src, file_count=100)

    t0 = time.perf_counter()
    strategy = _install_helpers._stage_copy_tree(src, dst)
    elapsed = time.perf_counter() - t0

    assert strategy == "robocopy"
    assert elapsed < 10.0, f"robocopy stage copy took {elapsed:.3f}s (expected <10.0s)"
    assert _collect_files(dst) == expected
