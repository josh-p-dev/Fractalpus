"""Behavioral regression tests for heartbeat duplicate auto-rotation guards."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
)


def _completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _make_daemon(
    tmp_path: Path,
    *,
    dry_run: bool,
    invoked: list[list[str]],
    new_cid: str = "new-cid-999",
) -> HeartbeatSupervisorDaemon:
    shifts_dir = tmp_path / ".ops" / "shifts"
    brain_dir = tmp_path / "brain"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    brain_dir.mkdir(parents=True, exist_ok=True)

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        invoked.append(cmd)
        if "launch-one" in cmd:
            return _completed(stdout=json.dumps({"conversation_id": new_cid}))
        return _completed()

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 15.0,
        worktree_probe=lambda: 1,
        clock=lambda: 1_700_000_000.0,
    )
    return HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        brain_dir=brain_dir,
        dry_run=dry_run,
        use_jev=False,
        governor=gov,
        subprocess_runner=fake_runner,
        active_process_checker=lambda _wt: False,
        live_state_checker=lambda _cid: "IDLE",
        clock=lambda: 1_700_000_000.0,
    )


def _write_bus_directory(repo_root: Path, entries: dict[str, Any]) -> Path:
    dir_path = repo_root / ".ops" / "bus_directory.json"
    dir_path.parent.mkdir(parents=True, exist_ok=True)
    dir_path.write_text(json.dumps({"entries": entries}), encoding="utf-8")
    return dir_path


def _base_card(cid: str, **extra: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "cid": cid,
        "role": "coordinator",
        "level": "L1",
        "slot": "cos-1",
        "status": "active",
    }
    card.update(extra)
    return card


@pytest.mark.parametrize("dry_run", [True, False])
def test_blocks_rotation_when_cid_in_previous_cids(tmp_path: Path, dry_run: bool) -> None:
    _write_bus_directory(
        tmp_path,
        {
            "@cos": {
                "conversation_id": "live-cid-456",
                "previous_cids": ["  OLD-CID-123  "],
            }
        },
    )
    invoked: list[list[str]] = []
    daemon = _make_daemon(tmp_path, dry_run=dry_run, invoked=invoked)
    state: dict[str, Any] = {"lanes": {"old-cid-123": {}}}

    result = daemon._auto_execute_red_shift_rotation(
        "old-cid-123",
        _base_card("old-cid-123"),
        lvl="L1",
        reasons=["compaction_threshold"],
        compactions=1,
        lane_state=state["lanes"]["old-cid-123"],
        state=state,
        now=1_700_000_000.0,
    )

    assert result is None
    assert invoked == []


def test_allows_rotation_for_active_cid_not_in_previous_cids(tmp_path: Path) -> None:
    _write_bus_directory(
        tmp_path,
        {
            "@cos": {
                "conversation_id": "live-cid-456",
                "previous_cids": ["old-cid-123"],
            }
        },
    )
    invoked: list[list[str]] = []
    daemon = _make_daemon(tmp_path, dry_run=False, invoked=invoked, new_cid="new-cid-789")
    state: dict[str, Any] = {"lanes": {"live-cid-456": {}}}

    result = daemon._auto_execute_red_shift_rotation(
        "live-cid-456",
        _base_card("live-cid-456"),
        lvl="L1",
        reasons=["compaction_threshold"],
        compactions=1,
        lane_state=state["lanes"]["live-cid-456"],
        state=state,
        now=1_700_000_000.0,
    )

    assert result is not None
    assert result["action"] == "autonomic_red_shift_rotation"
    assert result["new_cid"] == "new-cid-789"
    assert any("launch-one" in cmd for cmd in invoked)


@pytest.mark.parametrize(
    "card_override",
    [
        {"retired": True},
        {"archived": True},
        {"status": "retired"},
    ],
)
def test_blocks_rotation_for_inactive_card_flags(
    tmp_path: Path, card_override: dict[str, Any]
) -> None:
    invoked: list[list[str]] = []
    daemon = _make_daemon(tmp_path, dry_run=False, invoked=invoked)
    state: dict[str, Any] = {"lanes": {"cid-inactive": {}}}

    result = daemon._auto_execute_red_shift_rotation(
        "cid-inactive",
        _base_card("cid-inactive", **card_override),
        lvl="L1",
        reasons=["compaction_threshold"],
        compactions=1,
        lane_state=state["lanes"]["cid-inactive"],
        state=state,
        now=1_700_000_000.0,
    )

    assert result is None
    assert invoked == []


@pytest.mark.parametrize("mode", ["missing", "corrupt"])
def test_missing_or_corrupt_bus_directory_fails_open(tmp_path: Path, mode: str) -> None:
    if mode == "corrupt":
        dir_path = tmp_path / ".ops" / "bus_directory.json"
        dir_path.parent.mkdir(parents=True, exist_ok=True)
        dir_path.write_text("{not-valid-json", encoding="utf-8")

    invoked: list[list[str]] = []
    daemon = _make_daemon(tmp_path, dry_run=True, invoked=invoked)
    state: dict[str, Any] = {"lanes": {"cid-open": {}}}

    result = daemon._auto_execute_red_shift_rotation(
        "cid-open",
        _base_card("cid-open"),
        lvl="L1",
        reasons=["compaction_threshold"],
        compactions=1,
        lane_state=state["lanes"]["cid-open"],
        state=state,
        now=1_700_000_000.0,
    )

    assert result is not None
    assert result["would_rotate"] is True
    assert invoked == []
