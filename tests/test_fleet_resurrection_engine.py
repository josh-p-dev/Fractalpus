"""Behavioral tests for fractalpus.bus.fleet_resurrection and bus-resurrect CLI."""

from __future__ import annotations

import argparse
import io
import json
import time
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus.fleet_resurrection import (
    CLASS_ARCHIVED,
    CLASS_CORRUPTED_SHIFT_STATE,
    CLASS_STALLED,
    build_resurrection_plan,
    bus_resume_hook,
    compute_live_dispatch_budget,
    execute_resurrection_plan,
    is_corrupted_state_bytes,
    scan_worktrees_batch,
)
from fractalpus.commands import discover_commands


def _iso_now(offset_seconds: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat()


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def test_is_corrupted_state_bytes_detects_nul_and_truncated_json() -> None:
    corrupt_nul, reason_nul = is_corrupted_state_bytes(b"\x00" * 512)
    assert corrupt_nul is True
    assert reason_nul

    corrupt_trunc, reason_trunc = is_corrupted_state_bytes(b'{"shift_id": "s1", "state": "run')
    assert corrupt_trunc is True
    assert reason_trunc

    corrupt_ok, _ = is_corrupted_state_bytes(b'{"shift_id": "s1", "state": "running"}')
    assert corrupt_ok is False


def test_corrupted_shift_state_detection_and_quarantine(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    active_wt = tmp_path / "wt_active"
    active_wt.mkdir(parents=True)
    sentinel_file = active_wt / "uncommitted.txt"
    sentinel_file.write_text("keep my work", encoding="utf-8")

    # Zero-filled NUL-byte .fractalpus_shift_state.json
    nul_state = ops_dir / ".fractalpus_shift_state.json"
    nul_state.parent.mkdir(parents=True, exist_ok=True)
    nul_state.write_bytes(b"\x00" * 512)

    # Truncated JSON shift card
    trunc_card = shifts_dir / "shift-trunc.json"
    trunc_card.parent.mkdir(parents=True, exist_ok=True)
    trunc_card.write_text('{"shift_id": "shift-trunc", "status": "act', encoding="utf-8")

    plan = build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        current_boot_id="boot-new",
        stale_seconds=300.0,
        dry_run=True,
    )

    assert len(plan.corrupted_shift_states) >= 2
    assert all(
        item.classification == CLASS_CORRUPTED_SHIFT_STATE
        for item in plan.corrupted_shift_states
    )

    # Execute quarantine for real
    recorded_cmds: list[list[str]] = []

    def _runner(cmd: list[str]) -> tuple[int, str, str]:
        recorded_cmds.append(list(cmd))
        return (0, "", "")

    result = execute_resurrection_plan(plan, dry_run=False, command_runner=_runner)
    assert result.dry_run is False

    # Both corrupted files should be quarantined (renamed with .corrupt.*)
    assert not nul_state.exists()
    assert not trunc_card.exists()
    assert any(p.name.startswith(".fractalpus_shift_state.json.corrupt.") for p in nul_state.parent.iterdir())
    assert any(p.name.startswith("shift-trunc.json.corrupt.") for p in trunc_card.parent.iterdir())

    # Active worktree file must remain untouched
    assert sentinel_file.exists()
    assert sentinel_file.read_text(encoding="utf-8") == "keep my work"


def test_simulated_reboot_zombie_swarm_l3_and_worktree_preservation(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    dirty_wt = tmp_path / "wt_dirty_zombie"
    dirty_wt.mkdir(parents=True)
    dirty_file = dirty_wt / "feature.py"
    dirty_file.write_text("print('wip')\n", encoding="utf-8")

    healthy_wt = tmp_path / "wt_healthy"
    healthy_wt.mkdir(parents=True)

    # Zombie /swarm L3 from previous boot with dead PID
    _write_json(
        shifts_dir / "shift-zombie.json",
        {
            "conversation_id": "shift-zombie",
            "swarm_active": True,
            "level": "L3",
            "status": "running",
            "pid": 99999,
            "boot_id": "boot-old",
            "heartbeat_utc": _iso_now(-900),
            "worktree": str(dirty_wt),
        },
    )

    # Healthy shift on current boot with live PID and fresh heartbeat
    _write_json(
        shifts_dir / "shift-healthy.json",
        {
            "conversation_id": "shift-healthy",
            "swarm_active": True,
            "level": "L3",
            "status": "running",
            "pid": 4242,
            "boot_id": "boot-new",
            "heartbeat_utc": _iso_now(-5),
            "worktree": str(healthy_wt),
        },
    )

    def _pid_checker(pid: int) -> bool:
        return pid == 4242

    plan = build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        current_boot_id="boot-new",
        stale_seconds=300.0,
        pid_checker=_pid_checker,
        dry_run=True,
    )

    zombie_ids = {item.conversation_id for item in plan.zombie_swarm_l3}
    healthy_ids = {item.conversation_id for item in plan.healthy}
    assert "shift-zombie" in zombie_ids
    assert "shift-healthy" in healthy_ids

    executed_cmds: list[list[str]] = []

    def _runner(cmd: list[str]) -> tuple[int, str, str]:
        executed_cmds.append(list(cmd))
        return (0, "", "")

    execute_resurrection_plan(plan, dry_run=False, command_runner=_runner)

    # Ensure retire command preserves worktree via --no-worktree-cleanup
    all_cmd_strs = [" ".join(c) for c in executed_cmds]
    assert any("--no-worktree-cleanup" in s for s in all_cmd_strs), f"Expected --no-worktree-cleanup in {all_cmd_strs}"

    # All files in the active dirty worktree remain intact
    assert dirty_file.exists()
    assert dirty_file.read_text(encoding="utf-8") == "print('wip')\n"


def test_compute_live_dispatch_budget_scales_dynamically_with_headroom() -> None:
    high_budget = compute_live_dispatch_budget(
        per_worker_ram_mb=256.0,
        memory_sampler=lambda: (49152.0, 65536.0),  # 48 GB free, 64 GB total
        cpu_sampler=lambda: (32, 0.1),
    )
    low_budget = compute_live_dispatch_budget(
        per_worker_ram_mb=256.0,
        memory_sampler=lambda: (1024.0, 8192.0),  # 1 GB free, 8 GB total
        cpu_sampler=lambda: (4, 0.5),
    )

    assert high_budget["parallel_workers"] > low_budget["parallel_workers"]
    assert low_budget["parallel_workers"] >= 1
    assert high_budget["parallel_workers"] > 16  # no arbitrary low static cap


def test_scan_worktrees_batch_handles_non_repo_safely(tmp_path: Path) -> None:
    result = scan_worktrees_batch(tmp_path, check_unpushed=False, timeout=1.5)
    assert isinstance(result, dict)


def test_scale_and_latency_over_550_historical_cards(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    # 550 historical archived/completed shift cards
    for idx in range(550):
        _write_json(
            shifts_dir / f"hist-{idx:04d}.json",
            {
                "shift_id": f"hist-{idx:04d}",
                "status": "archived" if idx % 2 == 0 else "completed",
                "boot_id": "boot-old",
                "heartbeat_at": _iso_now(-86400),
            },
        )

    # 5 active / zombie / corrupted cards
    for idx in range(2):
        _write_json(
            shifts_dir / f"active-{idx}.json",
            {
                "shift_id": f"active-{idx}",
                "status": "running",
                "pid": 1000 + idx,
                "boot_id": "boot-new",
                "heartbeat_at": _iso_now(-10),
            },
        )
    for idx in range(2):
        _write_json(
            shifts_dir / f"zombie-{idx}.json",
            {
                "shift_id": f"zombie-{idx}",
                "mode": "swarm",
                "tier": "L3",
                "status": "running",
                "pid": 9000 + idx,
                "boot_id": "boot-old",
                "heartbeat_at": _iso_now(-1200),
            },
        )
    (shifts_dir / "corrupt-0.json").write_bytes(b"\x00" * 128)

    t0 = time.perf_counter()
    plan = build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        current_boot_id="boot-new",
        stale_seconds=300.0,
        pid_checker=lambda pid: pid in (1000, 1001),
        dry_run=True,
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 5.0, f"Plan scan took too long: {elapsed:.3f}s"
    assert plan.scanned_cards >= 555
    assert plan.skipped_archived >= 550
    assert CLASS_ARCHIVED in {CLASS_ARCHIVED, CLASS_STALLED}


def test_bus_resume_hook_returns_structured_payload(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    payload = bus_resume_hook(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        current_boot_id="boot-new",
        dry_run=True,
    )
    assert payload["hook"] == "bus-resume"
    assert "plan" in payload
    assert "execution" in payload


def test_cli_bus_resurrect_entrypoint_json_output(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        shifts_dir / "shift-cli.json",
        {
            "shift_id": "shift-cli",
            "status": "archived",
            "boot_id": "boot-old",
            "heartbeat_at": _iso_now(-3600),
        },
    )

    cmds = discover_commands()
    spec = cmds.get("bus-resurrect")
    assert spec is not None

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    args = parser.parse_args(
        [
            "bus-resurrect",
            "--ops-dir",
            str(ops_dir),
            "--shifts-dir",
            str(shifts_dir),
            "--dry-run",
            "--json",
        ]
    )

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = spec.handler(args)

    assert rc == 0
    data = json.loads(buf.getvalue())
    assert data["hook"] == "bus-resume"
    assert "plan" in data
    assert "execution" in data
