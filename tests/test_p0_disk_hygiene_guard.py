"""Behavioral tests for P0 autonomic disk-hygiene reaper and live free-disk safety floor."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from fractalpus.autopilot.heartbeat_cells import (
    discover_cell_names,
    disk_hygiene_cell,
)
from fractalpus.autopilot.heartbeat_cells.daemon import (
    HeartbeatSupervisorDaemon,
)
from fractalpus.bus import launch as launch_mod
from fractalpus.bus.launch_cells import disk_floor_gate

_GB = 1024**3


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


def test_heartbeat_cells_discovers_disk_hygiene_cell() -> None:
    assert "disk_hygiene_cell" in discover_cell_names()


def test_reap_stale_scratch_dirs_dry_run_and_live(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    stale_mtime = now - (7.0 * 3600.0)
    fresh_mtime = now - (1.0 * 3600.0)
    root = tmp_path / "scratch_root"
    root.mkdir()

    expected_stale = [
        _make_dir_with_file(root, "pytest-old-1", b"a" * 100, stale_mtime),
        _make_dir_with_file(root, "pytest-of-runner", b"b" * 200, stale_mtime),
        _make_dir_with_file(root, "blood-db-abc", b"c" * 300, stale_mtime),
        _make_dir_with_file(root, "blood_db_def", b"d" * 400, stale_mtime),
        _make_dir_with_file(root, "board-tests-xyz", b"e" * 500, stale_mtime),
    ]
    total_stale_bytes = 100 + 200 + 300 + 400 + 500

    # Fresh dir and unrelated dir and regular file matching pattern
    fresh_dir = _make_dir_with_file(root, "pytest-fresh-1", b"f" * 50, fresh_mtime)
    user_dir = _make_dir_with_file(root, "my-personal-notes", b"u" * 50, stale_mtime)
    matching_file = root / "pytest-regular-file.txt"
    matching_file.write_bytes(b"keep")
    os.utime(matching_file, (stale_mtime, stale_mtime))

    # Dry-run: nothing deleted, accurate counts/bytes
    dry = disk_hygiene_cell.reap_stale_scratch_dirs(
        scan_roots=[root],
        dry_run=True,
        now_ts=now,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["reaped"] == len(expected_stale)
    assert dry["bytes_reclaimed"] == total_stale_bytes
    assert dry["skipped_fresh"] == 1
    assert dry["skipped_protected"] == 0
    assert dry["skipped_symlink"] == 0
    assert dry["errors"] == []
    for d in expected_stale:
        assert d.exists()

    # Live run: stale dirs removed, everything else intact
    live = disk_hygiene_cell.reap_stale_scratch_dirs(
        scan_roots=[root],
        dry_run=False,
        now_ts=now,
    )
    assert live["ok"] is True
    assert live["dry_run"] is False
    assert live["reaped"] == len(expected_stale)
    assert live["bytes_reclaimed"] == total_stale_bytes
    assert live["skipped_fresh"] == 1
    assert live["errors"] == []
    for d in expected_stale:
        assert not d.exists()
    assert fresh_dir.exists()
    assert user_dir.exists()
    assert matching_file.exists()


def test_reap_preserves_git_worktrees_and_active_worktrees(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    stale_mtime = now - (12.0 * 3600.0)
    root = tmp_path / "scratch_root"
    root.mkdir()

    git_wt = _make_dir_with_file(root, "pytest-git-worktree", b"g" * 128, stale_mtime)
    (git_wt / ".git").write_text("gitdir: ../repo/.git/worktrees/x\n", encoding="utf-8")

    active_wt = _make_dir_with_file(root, "pytest-active-lane", b"a" * 128, stale_mtime)
    repo_wt = _make_dir_with_file(root, "pytest-repo-root", b"r" * 128, stale_mtime)
    disposable = _make_dir_with_file(root, "pytest-disposable", b"d" * 64, stale_mtime)

    result = disk_hygiene_cell.reap_stale_scratch_dirs(
        repo_root=repo_wt,
        scan_roots=[root],
        active_worktrees=[active_wt],
        dry_run=False,
        now_ts=now,
    )
    assert result["skipped_protected"] == 3
    assert result["reaped"] == 1
    assert result["bytes_reclaimed"] == 64
    assert git_wt.exists()
    assert active_wt.exists()
    assert repo_wt.exists()
    assert not disposable.exists()


def test_reap_refuses_symlinks_and_junctions(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    stale_mtime = now - (12.0 * 3600.0)
    root = tmp_path / "scratch_root"
    root.mkdir()

    external_top = _make_dir_with_file(tmp_path, "external_top", b"KEEP_TOP", stale_mtime)
    external_inner = _make_dir_with_file(tmp_path, "external_inner", b"KEEP_INNER", stale_mtime)

    top_link = root / "pytest-symlink-top"
    created_top = _make_dir_link(top_link, external_top)

    stale_parent = _make_dir_with_file(root, "pytest-with-inner-link", b"x" * 32, stale_mtime)
    inner_link = stale_parent / "linked_sub"
    created_inner = _make_dir_link(inner_link, external_inner)
    os.utime(stale_parent, (stale_mtime, stale_mtime))

    if not created_top and not created_inner:
        pytest.skip("OS does not permit creating symlinks or junctions in this environment")

    result = disk_hygiene_cell.reap_stale_scratch_dirs(
        scan_roots=[root],
        dry_run=False,
        now_ts=now,
    )
    assert result["skipped_symlink"] >= 1
    assert (external_top / "payload.bin").read_bytes() == b"KEEP_TOP"
    assert (external_inner / "payload.bin").read_bytes() == b"KEEP_INNER"


def test_reap_survives_locked_file_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_800_000_000.0
    stale_mtime = now - (12.0 * 3600.0)
    root = tmp_path / "scratch_root"
    root.mkdir()

    locked_dir = _make_dir_with_file(root, "pytest-locked", b"L" * 100, stale_mtime)
    unlocked_sibling_file = locked_dir / "unlocked.bin"
    unlocked_sibling_file.write_bytes(b"U" * 80)
    other_dir = _make_dir_with_file(root, "blood-db-free", b"F" * 120, stale_mtime)

    real_unlink = os.unlink

    def _flaky_unlink(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        if os.path.basename(str(path)) == "payload.bin" and "pytest-locked" in str(path):
            err = OSError(13, "The process cannot access the file because it is being used")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", _flaky_unlink)

    result = disk_hygiene_cell.reap_stale_scratch_dirs(
        scan_roots=[root],
        dry_run=False,
        now_ts=now,
    )
    assert result["ok"] is True
    assert result["skipped_locked"] >= 1
    assert not other_dir.exists()
    assert not unlocked_sibling_file.exists()
    assert (locked_dir / "payload.bin").exists()
    assert result["bytes_reclaimed"] == 200


def test_resolve_scratch_roots_and_stale_age_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "myrepo"
    ops_tmp = repo / ".ops" / "tmp"
    ops_tmp.mkdir(parents=True)
    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg_path.write_text(
        json.dumps({"autopilot": {"disk_hygiene": {"max_age_hours": 2.5}}}),
        encoding="utf-8",
    )

    roots = disk_hygiene_cell.resolve_scratch_roots(repo)
    norm_roots = {os.path.normcase(os.path.realpath(str(r))) for r in roots}
    assert os.path.normcase(os.path.realpath(tempfile.gettempdir())) in norm_roots
    assert os.path.normcase(os.path.realpath(str(ops_tmp))) in norm_roots

    monkeypatch.delenv("FRACTALPUS_DISK_HYGIENE_MAX_AGE_SEC", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISK_HYGIENE_MAX_AGE_HOURS", raising=False)
    assert disk_hygiene_cell.resolve_stale_age_sec(repo) == pytest.approx(2.5 * 3600.0)

    monkeypatch.setenv("FRACTALPUS_DISK_HYGIENE_MAX_AGE_HOURS", "1.5")
    assert disk_hygiene_cell.resolve_stale_age_sec(repo) == pytest.approx(1.5 * 3600.0)

    monkeypatch.setenv("FRACTALPUS_DISK_HYGIENE_MAX_AGE_SEC", "300")
    assert disk_hygiene_cell.resolve_stale_age_sec(repo) == pytest.approx(300.0)


def test_heartbeat_daemon_run_once_invokes_disk_hygiene_and_cadence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops" / "tmp").mkdir(parents=True)
    shifts = repo / ".ops" / "shifts"
    shifts.mkdir(parents=True)

    calls: list[dict[str, Any]] = []

    def _fake_reap(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"ok": True, "reaped": 2, "bytes_reclaimed": 2048}

    monkeypatch.setattr(
        "fractalpus.autopilot.heartbeat_cells.disk_hygiene_cell.reap_stale_scratch_dirs",
        _fake_reap,
    )
    monkeypatch.setattr(
        "fractalpus.autopilot.heartbeat_cells.sweep.reap_stale_scratch_dirs",
        _fake_reap,
    )
    hs_mod = sys.modules.get("fractalpus.autopilot.heartbeat_supervisor")
    if hs_mod is not None and hasattr(hs_mod, "reap_stale_scratch_dirs"):
        monkeypatch.setattr(hs_mod, "reap_stale_scratch_dirs", _fake_reap)

    clock_val = [1_800_000_000.0]
    daemon = HeartbeatSupervisorDaemon(
        repo_root=repo,
        shifts_dir=shifts,
        dry_run=True,
        use_jev=False,
        clock=lambda: clock_val[0],
        subprocess_runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""),
        active_process_checker=lambda _wt: False,
    )

    r1 = daemon.run_once()
    assert r1["ok"] is True
    assert r1["disk_hygiene"]["reaped"] == 2
    assert len(calls) == 1

    # Immediate second tick is skipped by cadence guard
    clock_val[0] += 30.0
    r2 = daemon.run_once()
    assert r2["disk_hygiene"]["skipped"] is True
    assert r2["disk_hygiene"]["reason"] == "cadence"
    assert len(calls) == 1

    # After 600s cadence elapses, reaper runs again
    clock_val[0] += 601.0
    r3 = daemon.run_once()
    assert r3["disk_hygiene"]["reaped"] == 2
    assert len(calls) == 2


def test_disk_floor_gate_blocks_low_repo_or_temp_and_allows_healthy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    temp_dir = tmp_path / "temp_dir"
    repo.mkdir()
    temp_dir.mkdir()
    monkeypatch.delenv("FRACTALPUS_DISK_FLOOR_GB", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_DISK_GUARD", raising=False)

    # Healthy: 50 GB free
    ok_healthy, rep_healthy = disk_floor_gate.enforce_disk_floor_gate(
        repo_root=repo,
        temp_dir=temp_dir,
        disk_usage_fn=lambda _p: types.SimpleNamespace(total=500 * _GB, used=450 * _GB, free=50 * _GB),
    )
    assert ok_healthy is True
    assert rep_healthy["status"] == "ok"
    assert rep_healthy["low_drives"] == []

    # Low: 8.5 GB free (< 15 GB floor)
    ok_low, rep_low = disk_floor_gate.enforce_disk_floor_gate(
        repo_root=repo,
        temp_dir=temp_dir,
        disk_usage_fn=lambda _p: types.SimpleNamespace(total=500 * _GB, used=491 * _GB, free=8.5 * _GB),
    )
    captured = capsys.readouterr()
    assert ok_low is False
    assert rep_low["status"] == "block"
    assert "8.50 GB free" in rep_low["alert"]
    assert "15.00 GB safety floor" in rep_low["alert"]
    assert "%TEMP%" in rep_low["alert"]
    assert "disk_space_below_safety_floor" in captured.err

    # Env override to 5 GB admits 8.5 GB
    monkeypatch.setenv("FRACTALPUS_DISK_FLOOR_GB", "5")
    ok_env, _ = disk_floor_gate.enforce_disk_floor_gate(
        repo_root=repo,
        temp_dir=temp_dir,
        disk_usage_fn=lambda _p: types.SimpleNamespace(total=500 * _GB, used=491 * _GB, free=8.5 * _GB),
    )
    assert ok_env is True

    # Config override (reset env)
    monkeypatch.delenv("FRACTALPUS_DISK_FLOOR_GB", raising=False)
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"safety_rails": {"min_free_disk_gb": 20.0}}),
        encoding="utf-8",
    )
    ok_cfg, rep_cfg = disk_floor_gate.enforce_disk_floor_gate(
        repo_root=repo,
        temp_dir=temp_dir,
        disk_usage_fn=lambda _p: types.SimpleNamespace(total=500 * _GB, used=482 * _GB, free=18.0 * _GB),
    )
    assert ok_cfg is False
    assert rep_cfg["floor_gb"] == pytest.approx(20.0)

    # ignore_disk_guard bypasses block with warning
    ok_ign, rep_ign = disk_floor_gate.enforce_disk_floor_gate(
        repo_root=repo,
        temp_dir=temp_dir,
        ignore_disk_guard=True,
        disk_usage_fn=lambda _p: types.SimpleNamespace(total=500 * _GB, used=498 * _GB, free=2.0 * _GB),
    )
    assert ok_ign is True
    assert rep_ign["status"] == "warn"
    assert rep_ign["ignored"] is True

    # FRACTALPUS_DISABLE_DISK_GUARD=1 bypasses block with warning
    monkeypatch.setenv("FRACTALPUS_DISABLE_DISK_GUARD", "1")
    ok_dis, rep_dis = disk_floor_gate.enforce_disk_floor_gate(
        repo_root=repo,
        temp_dir=temp_dir,
        disk_usage_fn=lambda _p: types.SimpleNamespace(total=500 * _GB, used=498 * _GB, free=2.0 * _GB),
    )
    assert ok_dis is True
    assert rep_dis["status"] == "warn"
    assert rep_dis["ignored"] is True


def test_gates_enforce_prelaunch_runs_disk_floor_even_without_legacy_disk_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.delenv("FRACTALPUS_DISABLE_DISK_GUARD", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISK_FLOOR_GB", raising=False)

    fake_ob = types.SimpleNamespace(_disk_guard=None, _disk_root_dedup_key=lambda p: str(p))
    monkeypatch.setattr(
        "fractalpus.bus.launch_cells.disk_floor_gate.shutil.disk_usage",
        lambda _p: types.SimpleNamespace(total=500 * _GB, used=496 * _GB, free=4.0 * _GB),
    )
    ok, report = launch_mod._enforce_prelaunch_disk_guard(
        [repo],
        repo_root=repo,
        org_bus_mod=fake_ob,
    )
    assert ok is False
    assert report is not None
    assert report["status"] == "block"
    assert "4.00 GB free" in report["alert"]
