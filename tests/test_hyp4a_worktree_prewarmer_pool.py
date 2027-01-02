"""Tests for adaptive worktree pre-warmer and ``fractalpus worktree-pool`` CLI (HYP-4A #9630)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from fractalpus.bus.speculative_worktree_prewarmer import (
    inspect_prewarm_pool,
    prewarm_slots,
    probe_ram_telemetry,
)

_GIB = 1024**3


class _FakeDiskUsage(NamedTuple):
    total: int
    used: int
    free: int


def _disk_usage_for_free_gb(free_gb: float):
    total = int(100 * _GIB)
    free = int(free_gb * _GIB)
    used = max(0, total - free)
    return lambda _path: _FakeDiskUsage(total=total, used=used, free=free)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("# test repo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _run_cli(*args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "worktree-pool", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return json.loads(proc.stdout)


def test_cli_warm_status_prune_roundtrip(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"

    warm = _run_cli(
        "warm",
        "--count",
        "2",
        "--min-free-gb",
        "0.0",
        "--estimated-slot-gb",
        "0.0",
        "--repo-root",
        str(repo),
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert warm["ok"] is True
    assert len(warm["created"]) == 2
    created_paths = [Path(slot["worktree_path"]) for slot in warm["created"]]
    for wt_path in created_paths:
        assert wt_path.is_dir()

    status = _run_cli(
        "status",
        "--repo-root",
        str(repo),
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert status["ready_count"] == 2
    assert status["claimed_count"] == 0
    assert "free_disk_gb" in status
    assert "ram" in status

    prune = _run_cli(
        "prune",
        "--all",
        "--repo-root",
        str(repo),
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert prune["ok"] is True
    assert len(prune["evicted"]) == 2
    for wt_path in created_paths:
        assert not wt_path.exists()

    after = _run_cli(
        "status",
        "--repo-root",
        str(repo),
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert after["ready_count"] == 0


def test_low_disk_backpressure_includes_plain_english_reason(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"

    result = prewarm_slots(
        repo,
        count=2,
        ops_dir=ops_dir,
        min_free_gb=20.0,
        estimated_slot_gb=2.0,
        disk_usage_fn=_disk_usage_for_free_gb(5.0),
    )
    assert result["ok"] is True
    assert result["created"] == []
    assert result["skipped_reason"] == "disk_floor_backpressure"
    assert isinstance(result["reason"], str) and "disk" in result["reason"].lower()


def test_ram_backpressure_pauses_and_bounds_prewarming(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"

    paused = prewarm_slots(
        repo,
        count=3,
        ops_dir=ops_dir,
        min_free_gb=1.0,
        estimated_slot_gb=1.0,
        min_free_ram_gb=8.0,
        estimated_slot_ram_gb=2.0,
        disk_usage_fn=_disk_usage_for_free_gb(50.0),
        ram_probe_fn=lambda: {"available": True, "total_gb": 16.0, "free_gb": 4.0, "source": "fake"},
    )
    assert paused["ok"] is True
    assert paused["created"] == []
    assert paused["skipped_reason"] == "ram_floor_backpressure"
    assert isinstance(paused["reason"], str) and "ram" in paused["reason"].lower()

    bounded = prewarm_slots(
        repo,
        count=5,
        ops_dir=ops_dir,
        min_free_gb=1.0,
        estimated_slot_gb=1.0,
        min_free_ram_gb=4.0,
        estimated_slot_ram_gb=2.0,
        disk_usage_fn=_disk_usage_for_free_gb(50.0),
        ram_probe_fn=lambda: {"available": True, "total_gb": 16.0, "free_gb": 9.0, "source": "fake"},
    )
    assert bounded["ok"] is True
    assert bounded["allowed"] == 2
    assert len(bounded["created"]) == 2

    pool = inspect_prewarm_pool(
        repo,
        ops_dir=ops_dir,
        disk_usage_fn=_disk_usage_for_free_gb(50.0),
        ram_probe_fn=lambda: {"available": True, "total_gb": 16.0, "free_gb": 9.0, "source": "fake"},
    )
    assert pool["ready_count"] == 2
    assert pool["ram"]["free_gb"] == 9.0


def test_probe_ram_telemetry_returns_well_formed_dict() -> None:
    ram = probe_ram_telemetry()
    assert isinstance(ram, dict)
    assert "available" in ram
    assert "total_gb" in ram
    assert "free_gb" in ram
    assert "source" in ram


def test_command_spec_argparse_dispatch(tmp_path: Path, capsys) -> None:
    import argparse

    from fractalpus.commands import get_command_spec

    spec = get_command_spec("worktree-pool")
    assert spec is not None

    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    args = parser.parse_args(
        [
            "worktree-pool",
            "status",
            "--repo-root",
            str(repo),
            "--ops-dir",
            str(ops_dir),
            "--json",
        ]
    )
    rc = spec.handler(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready_count"] == 0
    assert payload["claimed_count"] == 0
    assert "free_disk_gb" in payload
    assert "ram" in payload
