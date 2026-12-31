"""Behavioral tests for the Pure-Blood S0 disk-hygiene scratch classification bridge."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from fractalpus.autopilot.heartbeat_cells import disk_hygiene_cell
from fractalpus.autopilot.heartbeat_cells import native_disk_reap_bridge as bridge


def _make_dir_with_file(parent: Path, name: str, content: bytes, mtime: float) -> Path:
    d = parent / name
    d.mkdir(parents=True, exist_ok=True)
    f = d / "payload.bin"
    f.write_bytes(content)
    os.utime(f, (mtime, mtime))
    os.utime(d, (mtime, mtime))
    return d


def _make_dir_link(link: Path, target: Path) -> bool:
    """Create a directory symlink or Windows NTFS junction; return False if OS refuses."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
                check=False,
            )
            return proc.returncode == 0
        return False


def test_plan_classifies_stale_scratch_and_sums_reclaimable_bytes(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    stale_mtime = now - (7.0 * 3600.0)
    fresh_mtime = now - (1.0 * 3600.0)
    root = tmp_path / "scratch_root"
    root.mkdir()

    _make_dir_with_file(root, "pytest-old-1", b"a" * 100, stale_mtime)
    _make_dir_with_file(root, "pytest-of-runner", b"b" * 200, stale_mtime)
    _make_dir_with_file(root, "blood-db-abc", b"c" * 300, stale_mtime)
    _make_dir_with_file(root, "blood_db_def", b"d" * 400, stale_mtime)
    _make_dir_with_file(root, "board-tests-xyz", b"e" * 500, stale_mtime)

    _make_dir_with_file(root, "pytest-fresh-1", b"f" * 50, fresh_mtime)
    _make_dir_with_file(root, "my-personal-notes", b"u" * 70, stale_mtime)
    reg_file = root / "pytest-regular-file.txt"
    reg_file.write_bytes(b"keep")
    os.utime(reg_file, (stale_mtime, stale_mtime))

    plan = bridge.plan_scratch_reap([root], now_ts=now, force_python=True)
    assert plan["ok"] is True
    assert plan["backend"] == "python_fallback"
    assert plan["used_native"] is False
    assert plan["fallback_reason"] == "force_python"
    assert plan["reclaimable_bytes"] == 1500
    assert plan["counts"]["stale_scratch"] == 5
    assert plan["counts"]["fresh"] == 1
    assert plan["counts"]["non_fractalpus"] == 1
    assert plan["counts"]["not_dir"] == 1


def test_plan_preserves_git_markers_and_protected_worktrees(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    stale_mtime = now - (10.0 * 3600.0)
    root = tmp_path / "scratch_root"
    root.mkdir()

    git_wt = _make_dir_with_file(root, "pytest-git-wt", b"g" * 128, stale_mtime)
    (git_wt / ".git").write_text("gitdir: ../repo/.git/worktrees/x\n", encoding="utf-8")
    active_wt = _make_dir_with_file(root, "pytest-active-wt", b"a" * 128, stale_mtime)
    _make_dir_with_file(root, "pytest-disposable", b"d" * 64, stale_mtime)

    plan = bridge.plan_scratch_reap(
        [root],
        protected_paths=[active_wt],
        now_ts=now,
        force_python=True,
    )
    assert plan["counts"]["protected_worktree"] == 2
    assert plan["counts"]["stale_scratch"] == 1
    assert plan["reclaimable_bytes"] == 64

    by_name = {d["name"]: d for d in plan["decisions"]}
    assert by_name["pytest-git-wt"]["classification"] == "protected_worktree"
    assert by_name["pytest-git-wt"]["reap"] is False
    assert by_name["pytest-active-wt"]["classification"] == "protected_worktree"
    assert by_name["pytest-active-wt"]["reap"] is False
    assert by_name["pytest-disposable"]["classification"] == "stale_scratch"
    assert by_name["pytest-disposable"]["reap"] is True


def test_plan_refuses_symlinks_and_junctions(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    stale_mtime = now - (10.0 * 3600.0)
    root = tmp_path / "scratch_root"
    root.mkdir()

    external_target = _make_dir_with_file(tmp_path, "external_keep", b"KEEP", stale_mtime)
    top_link = root / "pytest-symlink-top"
    if not _make_dir_link(top_link, external_target):
        pytest.skip("OS does not permit creating symlinks or junctions in this environment")

    plan = bridge.plan_scratch_reap([root], now_ts=now, force_python=True)
    assert plan["counts"]["symlink_or_junction"] == 1
    assert plan["reclaimable_bytes"] == 0
    by_name = {d["name"]: d for d in plan["decisions"]}
    assert by_name["pytest-symlink-top"]["classification"] == "symlink_or_junction"
    assert by_name["pytest-symlink-top"]["reap"] is False


def test_bridge_env_disable_and_native_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [
        {
            "path": "scratch/pytest-stale",
            "name": "pytest-stale",
            "is_dir": True,
            "is_reparse_or_symlink": False,
            "age_sec": 25000.0,
            "has_git_marker": False,
            "size_bytes": 4096,
        },
        {
            "path": "scratch/pytest-fresh",
            "name": "pytest-fresh",
            "is_dir": True,
            "is_reparse_or_symlink": False,
            "age_sec": 60.0,
            "has_git_marker": False,
            "size_bytes": 1024,
        },
        {
            "path": "scratch/other-dir",
            "name": "other-dir",
            "is_dir": True,
            "is_reparse_or_symlink": False,
            "age_sec": 50000.0,
            "has_git_marker": False,
            "size_bytes": 2048,
        },
    ]

    monkeypatch.setenv("FRACTALPUS_DISK_REAP_S0_DISABLE", "1")
    py_res = bridge.classify_scratch_entries(entries)
    assert py_res["backend"] == "python_fallback"
    assert py_res["used_native"] is False
    assert py_res["fallback_reason"] == "disabled_by_env"
    assert py_res["reclaimable_bytes"] == 4096

    monkeypatch.delenv("FRACTALPUS_DISK_REAP_S0_DISABLE", raising=False)
    native_bin = bridge.resolve_disk_reap_s0_binary()
    if native_bin is None:
        missing_res = bridge.classify_scratch_entries(entries)
        assert missing_res["backend"] == "python_fallback"
        assert missing_res["used_native"] is False
        assert missing_res["fallback_reason"] == "native_binary_not_found"
    else:
        native_res = bridge.classify_scratch_entries(entries, binary_path=native_bin)
        assert native_res["backend"] == "native_blood_s0"
        assert native_res["used_native"] is True
        assert native_res["fallback_reason"] is None
        assert native_res["reclaimable_bytes"] == py_res["reclaimable_bytes"]
        assert native_res["decisions"] == py_res["decisions"]


def test_reap_stale_scratch_dirs_wires_s0_bridge(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    stale_mtime = now - (8.0 * 3600.0)
    root = tmp_path / "scratch_root"
    root.mkdir()

    stale_dir = _make_dir_with_file(root, "pytest-wired-stale", b"z" * 256, stale_mtime)
    result = disk_hygiene_cell.reap_stale_scratch_dirs(
        scan_roots=[root],
        dry_run=True,
        now_ts=now,
    )
    assert result["ok"] is True
    assert result["reaped"] == 1
    assert result["bytes_reclaimed"] == 256
    assert result["s0_backend"] in {"python_fallback", "native_blood_s0"}
    assert isinstance(result["s0_used_native"], bool)
    assert stale_dir.exists()


def test_heartbeat_supervisor_reap_stale_scratch_dirs_live_entrypoint(tmp_path: Path) -> None:
    """Invoke live heartbeat_supervisor entrypoint to satisfy ORGAN_WIRING_GATE Rule 3."""
    from fractalpus.autopilot import heartbeat_supervisor

    now = 1_700_000_000.0
    stale_dir = tmp_path / "pytest-live-stale"
    stale_dir.mkdir()
    stale_file = stale_dir / "payload.bin"
    stale_file.write_bytes(b"z" * 16)
    os.utime(stale_file, (now - 8 * 3600, now - 8 * 3600))
    os.utime(stale_dir, (now - 8 * 3600, now - 8 * 3600))

    fresh_dir = tmp_path / "pytest-live-fresh"
    fresh_dir.mkdir()
    os.utime(fresh_dir, (now - 60, now - 60))

    protected_dir = tmp_path / "pytest-live-protected"
    protected_dir.mkdir()
    (protected_dir / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
    os.utime(protected_dir, (now - 8 * 3600, now - 8 * 3600))

    result = heartbeat_supervisor.reap_stale_scratch_dirs(
        scan_roots=[tmp_path],
        now_ts=now,
    )
    assert result["ok"] is True
    assert result["reaped"] == 1
    assert not stale_dir.exists()
    assert fresh_dir.exists()
    assert protected_dir.exists()
