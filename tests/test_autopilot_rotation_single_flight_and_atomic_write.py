"""Behavioral unit tests for rotation single-flight locking, multi-repo parent CID isolation,
and Windows-safe atomic JSON writes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.autopilot.daemon_supervisor import _atomic_write_json
from fractalpus.autopilot.heartbeat_cells.rotation import _rotation_single_flight_key
from fractalpus.autopilot.heartbeat_supervisor import HeartbeatSupervisorDaemon
from fractalpus.autopilot.multi_repo_hub import (
    enroll_repo,
    resolve_repo_scoped_parent_cid,
)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _make_daemon(
    repo_root: Path,
    shifts_dir: Path,
    subprocess_runner: Any,
) -> HeartbeatSupervisorDaemon:
    return HeartbeatSupervisorDaemon(
        repo_root=repo_root,
        shifts_dir=shifts_dir,
        state_path=repo_root / ".ops" / "heartbeat_state.json",
        brain_dir=repo_root / ".ops" / "brain",
        dry_run=False,
        subprocess_runner=subprocess_runner,
    )


def test_repeated_red_ticks_spawn_at_most_one_rotated_successor(tmp_path: Path) -> None:
    """Repeated RED ticks on the same (repo_root, source_l0_cid, target_slot) spawn at most 1 successor."""
    repo_root = tmp_path / "repo_alpha"
    shifts_dir = repo_root / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    source_cid = "l0-source-alpha-001"
    card_path = shifts_dir / f"{source_cid}.json"
    card: dict[str, Any] = {
        "cid": source_cid,
        "level": "L0",
        "role": "coordinator",
        "slot": "l0_s1",
        "status": "active",
        "repo_root": str(repo_root),
        "watchdog_zone": "RED",
        "compactions": 1,
        "_card_path": str(card_path),
    }
    _write_json(card_path, {k: v for k, v in card.items() if not k.startswith("_")})

    launch_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> SimpleNamespace:
        if cmd[:3] == ["fractalpus", "bus", "launch-one"]:
            launch_cmds.append(list(cmd))
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"conversation_id": f"l0-succ-{len(launch_cmds)}"}),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    daemon = _make_daemon(repo_root, shifts_dir, fake_runner)
    now = 1_700_000_000.0
    state: dict[str, Any] = {"lanes": {source_cid: {}}}

    first = daemon._auto_execute_red_shift_rotation(
        source_cid,
        card,
        lvl="L0",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        lane_state=state["lanes"][source_cid],
        state=state,
        now=now,
        all_cards_by_cid={source_cid: card},
    )
    assert first is not None
    assert first["action"] == "autonomic_red_shift_rotation"
    assert first["new_cid"] == "l0-succ-1"
    assert len(launch_cmds) == 1

    # Simulate a second RED tick even with a fresh in-memory lane_state and stale card copy
    # (without _card_path) so the on-disk single-flight claim lock must enforce at-most-once.
    stale_card = {k: v for k, v in card.items() if k != "_card_path"}
    fresh_state: dict[str, Any] = {"lanes": {source_cid: {}}}
    second = daemon._auto_execute_red_shift_rotation(
        source_cid,
        stale_card,
        lvl="L0",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        lane_state=fresh_state["lanes"][source_cid],
        state=fresh_state,
        now=now + 5.0,
        all_cards_by_cid={source_cid: stale_card},
    )
    assert second is not None
    assert second["action"] == "skip_autonomic_red_shift_rotation"
    assert second["reason"] == "rotation_already_in_progress"
    assert second["existing_successor_cid"] == "l0-succ-1"
    assert len(launch_cmds) == 1

    # Even if bus_directory.json is absent, the on-disk single-flight completed claim
    # still blocks any duplicate spawn.
    bus_dir_file = repo_root / ".ops" / "bus_directory.json"
    if bus_dir_file.is_file():
        bus_dir_file.unlink()
    third_state: dict[str, Any] = {"lanes": {source_cid: {}}}
    third = daemon._auto_execute_red_shift_rotation(
        source_cid,
        stale_card,
        lvl="L0",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        lane_state=third_state["lanes"][source_cid],
        state=third_state,
        now=now + 10.0,
        all_cards_by_cid={source_cid: stale_card},
    )
    assert third is not None
    assert third["action"] == "skip_autonomic_red_shift_rotation"
    assert third["reason"] == "rotation_claim_completed"
    assert third["existing_successor_cid"] == "l0-succ-1"
    assert len(launch_cmds) == 1


def test_in_progress_single_flight_lock_blocks_concurrent_red_tick(tmp_path: Path) -> None:
    """An active in_progress claim for (repo_root, source_cid, target_slot) blocks concurrent spawns."""
    repo_root = tmp_path / "repo_lock"
    shifts_dir = repo_root / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    source_cid = "l0-source-lock-002"
    target_slot = "l0_s2"
    sf_key = _rotation_single_flight_key(repo_root, source_cid, target_slot)
    claim_path = repo_root / ".ops" / "autopilot" / "rotation_locks" / f"{sf_key}.claim.json"
    now = 1_700_000_500.0
    _write_json(
        claim_path,
        {
            "from_cid": source_cid,
            "single_flight_key": sf_key,
            "repo_root": str(repo_root),
            "pid": os.getpid(),
            "status": "in_progress",
            "started_at": now - 10.0,
            "level": "L0",
            "role": "coordinator",
            "next_slot": target_slot,
        },
    )

    launch_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> SimpleNamespace:
        launch_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout='{"conversation_id": "should-not-run"}', stderr="")

    daemon = _make_daemon(repo_root, shifts_dir, fake_runner)
    card: dict[str, Any] = {
        "cid": source_cid,
        "level": "L0",
        "role": "coordinator",
        "slot": "l0_s1",
        "status": "active",
        "repo_root": str(repo_root),
    }
    state: dict[str, Any] = {"lanes": {source_cid: {}}}

    result = daemon._auto_execute_red_shift_rotation(
        source_cid,
        card,
        lvl="L0",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        lane_state=state["lanes"][source_cid],
        state=state,
        now=now,
        all_cards_by_cid={source_cid: card},
    )
    assert result is not None
    assert result["action"] == "skip_autonomic_red_shift_rotation"
    assert result["reason"] == "rotation_lock_held"
    assert launch_cmds == []


def test_live_successor_dedup_on_active_target_slot_successor(tmp_path: Path) -> None:
    """An active card already occupying target_slot triggers active_target_slot_successor dedup."""
    repo_root = tmp_path / "repo_dedup"
    shifts_dir = repo_root / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    source_cid = "l0-source-slot-003"
    live_succ_cid = "l0-live-target-slot-004"
    source_card: dict[str, Any] = {
        "cid": source_cid,
        "level": "L0",
        "role": "coordinator",
        "slot": "l0_s1",
        "status": "active",
        "repo_root": str(repo_root),
    }
    # Intentionally omit parent_cid/rotated_from so dedup must match via target_slot ("l0_s2").
    successor_card: dict[str, Any] = {
        "cid": live_succ_cid,
        "level": "L0",
        "role": "coordinator",
        "slot": "l0_s2",
        "status": "active",
        "repo_root": str(repo_root),
    }
    all_cards = {source_cid: source_card, live_succ_cid: successor_card}

    launch_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> SimpleNamespace:
        launch_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout='{"conversation_id": "dup"}', stderr="")

    daemon = _make_daemon(repo_root, shifts_dir, fake_runner)
    found = daemon._find_active_rotation_successor(
        source_cid,
        source_card,
        lvl="L0",
        all_cards_by_cid=all_cards,
    )
    assert found == (live_succ_cid, "active_target_slot_successor")

    state: dict[str, Any] = {"lanes": {source_cid: {}}}
    result = daemon._auto_execute_red_shift_rotation(
        source_cid,
        source_card,
        lvl="L0",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        lane_state=state["lanes"][source_cid],
        state=state,
        now=1_700_001_000.0,
        all_cards_by_cid=all_cards,
    )
    assert result is not None
    assert result["action"] == "skip_autonomic_red_shift_rotation"
    assert result["reason"] == "rotation_already_in_progress"
    assert result["match_source"] == "active_target_slot_successor"
    assert result["existing_successor_cid"] == live_succ_cid
    assert launch_cmds == []


def test_multi_repo_hub_never_bleeds_repo_b_pinned_l0_into_repo_a(tmp_path: Path) -> None:
    """Two enrolled repos sharing a shifts_dir never bleed Repo B's pinned L0 into Repo A."""
    hub_dir = tmp_path / "hub"
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    shared_shifts = tmp_path / "shared_shifts"
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)
    shared_shifts.mkdir(parents=True)

    enroll_repo(repo_a, shifts_dir=shared_shifts, hub_dir=hub_dir)
    enroll_repo(repo_b, shifts_dir=shared_shifts, hub_dir=hub_dir)

    _write_json(
        shared_shifts / "l0-repo-b-pinned.json",
        {
            "cid": "l0-repo-b-pinned",
            "tier": "L0",
            "role": "l0",
            "status": "active",
            "pinned": True,
            "repo_root": str(repo_b),
            "updated_utc": "2026-12-30T23:59:59Z",
        },
    )
    _write_json(
        shared_shifts / "l0-repo-a-active.json",
        {
            "cid": "l0-repo-a-active",
            "tier": "L0",
            "role": "l0",
            "status": "active",
            "pinned": False,
            "repo_root": str(repo_a),
            "updated_utc": "2026-12-30T20:00:00Z",
        },
    )

    assert resolve_repo_scoped_parent_cid(repo_a, shifts_dir=shared_shifts) == "l0-repo-a-active"
    assert resolve_repo_scoped_parent_cid(repo_b, shifts_dir=shared_shifts) == "l0-repo-b-pinned"

    # Even if Repo A has no active L0 card and Repo B's pinned L0 is passed as fallback_cid,
    # resolve_repo_scoped_parent_cid must refuse cross-repo bleed and return "".
    (shared_shifts / "l0-repo-a-active.json").unlink()
    assert (
        resolve_repo_scoped_parent_cid(
            repo_a,
            shifts_dir=shared_shifts,
            fallback_cid="l0-repo-b-pinned",
        )
        == ""
    )


def test_rotation_l0_parent_cid_and_non_l0_cross_repo_fallback(tmp_path: Path) -> None:
    """L0 rotation passes ['--parent-cid', cid]; non-L0 replaces cross-repo parent via repo-scoped lookup."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    shared_shifts = tmp_path / "shared_shifts"
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)
    shared_shifts.mkdir(parents=True)

    # Seed Repo A's active L0 and Repo B's pinned L0 in shared_shifts.
    _write_json(
        shared_shifts / "l0-repo-a-current.json",
        {
            "cid": "l0-repo-a-current",
            "tier": "L0",
            "level": "L0",
            "role": "l0",
            "status": "active",
            "repo_root": str(repo_a),
        },
    )
    _write_json(
        shared_shifts / "l0-repo-b-pinned.json",
        {
            "cid": "l0-repo-b-pinned",
            "tier": "L0",
            "level": "L0",
            "role": "l0",
            "status": "active",
            "pinned": True,
            "repo_root": str(repo_b),
        },
    )

    captured_launch_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> SimpleNamespace:
        if cmd[:3] == ["fractalpus", "bus", "launch-one"]:
            captured_launch_cmds.append(list(cmd))
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"conversation_id": f"rot-new-{len(captured_launch_cmds)}"}),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    daemon = _make_daemon(repo_a, shared_shifts, fake_runner)
    now = 1_700_002_000.0

    # 1) L0 rotation must pass ["--parent-cid", source_l0_cid].
    l0_source_cid = "l0-repo-a-old"
    l0_card: dict[str, Any] = {
        "cid": l0_source_cid,
        "level": "L0",
        "role": "coordinator",
        "slot": "l0_s1",
        "status": "active",
        "repo_root": str(repo_a),
    }
    l0_state: dict[str, Any] = {"lanes": {l0_source_cid: {}}}
    l0_res = daemon._auto_execute_red_shift_rotation(
        l0_source_cid,
        l0_card,
        lvl="L0",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        lane_state=l0_state["lanes"][l0_source_cid],
        state=l0_state,
        now=now,
        all_cards_by_cid={l0_source_cid: l0_card},
    )
    assert l0_res is not None
    assert l0_res["action"] == "autonomic_red_shift_rotation"
    l0_cmd = captured_launch_cmds[0]
    p_idx = l0_cmd.index("--parent-cid")
    assert l0_cmd[p_idx + 1] == l0_source_cid

    # 2) Non-L0 (L1) rotation with a cross-repo parent_cid pointing to Repo B's pinned L0
    # must fall back to Repo A's scoped L0 ("l0-repo-a-current"), never Repo B's pinned L0.
    l1_source_cid = "l1-repo-a-worker"
    l1_card: dict[str, Any] = {
        "cid": l1_source_cid,
        "level": "L1",
        "role": "builder",
        "slot": "l1_s1",
        "status": "active",
        "repo_root": str(repo_a),
        "parent_cid": "l0-repo-b-pinned",
    }
    repo_b_card: dict[str, Any] = {
        "cid": "l0-repo-b-pinned",
        "level": "L0",
        "role": "coordinator",
        "status": "active",
        "pinned": True,
        "repo_root": str(repo_b),
    }
    l1_state: dict[str, Any] = {"lanes": {l1_source_cid: {}}}
    l1_res = daemon._auto_execute_red_shift_rotation(
        l1_source_cid,
        l1_card,
        lvl="L1",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        lane_state=l1_state["lanes"][l1_source_cid],
        state=l1_state,
        now=now + 10.0,
        all_cards_by_cid={l1_source_cid: l1_card, "l0-repo-b-pinned": repo_b_card},
    )
    assert l1_res is not None
    assert l1_res["action"] == "autonomic_red_shift_rotation"
    l1_cmd = captured_launch_cmds[1]
    l1_p_idx = l1_cmd.index("--parent-cid")
    assert l1_cmd[l1_p_idx + 1] == "l0-repo-a-current"
    assert "l0-repo-b-pinned" not in l1_cmd


def test_atomic_write_json_survives_transient_permission_and_winerror_32(tmp_path: Path) -> None:
    """_atomic_write_json retries transient PermissionError / WinError 32 and writes cleanly."""
    target = tmp_path / "autopilot_daemon.json"
    payload = {"status": "healthy", "tick_count": 42}
    attempts = 0
    sleep_delays: list[float] = []

    def flaky_replace(src: str | Path, dst: str | Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError(13, "Access is denied")
        if attempts == 2:
            err = OSError(13, "The process cannot access the file because it is being used by another process")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        os.replace(src, dst)

    result_path = _atomic_write_json(
        target,
        payload,
        max_retries=4,
        base_delay_sec=0.01,
        replace_fn=flaky_replace,
        sleep_fn=sleep_delays.append,
    )

    assert result_path == target
    assert attempts == 3
    assert len(sleep_delays) == 2
    assert all(d > 0.0 for d in sleep_delays)
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_json_cleans_up_temp_file_on_terminal_failure(tmp_path: Path) -> None:
    """_atomic_write_json removes its temp file and re-raises on terminal PermissionError."""
    target = tmp_path / "autopilot_daemon.json"
    attempts = 0
    sleep_delays: list[float] = []

    def always_denied(_src: str | Path, _dst: str | Path) -> None:
        nonlocal attempts
        attempts += 1
        raise PermissionError(13, "Access is denied")

    with pytest.raises(PermissionError, match="Access is denied"):
        _atomic_write_json(
            target,
            {"status": "blocked"},
            max_retries=2,
            base_delay_sec=0.01,
            replace_fn=always_denied,
            sleep_fn=sleep_delays.append,
        )

    assert attempts == 3  # initial attempt + 2 retries
    assert len(sleep_delays) == 2
    assert not target.exists()
    assert list(tmp_path.glob("*.tmp")) == []
