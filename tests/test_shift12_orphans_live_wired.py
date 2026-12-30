"""End-to-end live wiring tests for the 5 Shift-12 orphan modules.

Verifies real execution through the live runtime callers without mock tautologies:
1. ``fractalpus.bus.s0_ipc_client`` via ``native_dispatch`` & ``bus.status.cmd_status``
2. ``fractalpus.fleet.self_healer`` via ``fleet_coordinator.run_wave(self_heal=True)``
3. ``fractalpus.fleet.cross_project_handoff`` via ``fleet_coordinator.run_wave(emit_handoffs=True)``
4. ``fractalpus.autopilot.fast_boot_watchdog`` via ``StuckSwarmDetector.run_once()``
5. ``fractalpus.reopen_radar.autonomic_feedback`` via ``auto_ingest_closeout_memory()``
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from fractalpus.autopilot.stuck_swarm_detector import StuckSwarmDetector
from fractalpus.bus import native_dispatch
from fractalpus.bus.s0_ipc_client import DEFAULT_STATE_FILENAME
from fractalpus.bus.status import cmd_status
from fractalpus.fleet.fleet_coordinator import run_wave
from fractalpus.fleet.fleet_manifest import FleetManifest, FleetRepo
from fractalpus.reopen_radar.auto_ingest import auto_ingest_closeout_memory


def test_s0_ipc_client_wired_into_native_dispatch_and_bus_status(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """When native binary is missing and no daemon is running, dispatch falls back cleanly."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    # Point native binary override at a non-existent path so fallback is deterministic.
    monkeypatch.setenv(native_dispatch.ENV_NATIVE_BIN, str(tmp_path / "missing-native"))
    monkeypatch.delenv(native_dispatch.ENV_DISABLE_NATIVE, raising=False)

    # 1. No S0 IPC state file: _try_s0_ipc_dispatch returns None and dispatch_status falls back.
    res_no_state = native_dispatch.dispatch_status(repo_root=tmp_path, ops_dir=ops_dir, shifts_dir=shifts_dir)
    assert res_no_state.backend == native_dispatch.BACKEND_PYTHON_FALLBACK

    # 2. Stale/unreachable S0 IPC state file: _try_s0_ipc_dispatch fails closed and falls back.
    (ops_dir / DEFAULT_STATE_FILENAME).write_text(
        json.dumps({"endpoint": "127.0.0.1:1", "pid": 999999}), encoding="utf-8"
    )
    res_stale = native_dispatch.dispatch_status(repo_root=tmp_path, ops_dir=ops_dir, shifts_dir=shifts_dir)
    assert res_stale.backend == native_dispatch.BACKEND_PYTHON_FALLBACK

    # 3. cmd_status invokes dispatch_status and still emits valid JSON status view.
    args = argparse.Namespace(
        repo=str(tmp_path),
        shifts_dir=str(shifts_dir),
        format="json",
        tree=False,
        summary=False,
        manifest=[],
    )
    rc = cmd_status(args)
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert isinstance(payload, (dict, list))


def test_self_healer_and_cross_project_handoff_wired_into_fleet_run_wave(tmp_path: Path) -> None:
    """run_wave runs FleetSelfHealer and emits CrossProjectHandoffRelay envelopes to dependents."""
    upstream_dir = tmp_path / "upstream"
    downstream_dir = tmp_path / "downstream"
    upstream_dir.mkdir()
    downstream_dir.mkdir()
    lease_dir = tmp_path / "leases"
    state_path = tmp_path / "wave_state.json"

    manifest = FleetManifest(
        repos=[
            FleetRepo(name="upstream", path=str(upstream_dir), visibility="private", depends_on=[]),
            FleetRepo(name="downstream", path=str(downstream_dir), visibility="private", depends_on=["upstream"]),
        ]
    )

    def _ok_runner(repo: FleetRepo, _tokens: dict[str, int]) -> dict[str, object]:
        return {"ok": True, "status": "merged", "repo": repo.name}

    result = run_wave(
        manifest,
        lease_dir=lease_dir,
        state_path=state_path,
        runner=_ok_runner,
        self_heal=True,
        emit_handoffs=True,
        dry_run=False,
    )

    assert "self_heal" in result
    assert isinstance(result["self_heal"], dict)
    assert "handoffs" in result
    assert len(result["handoffs"]) >= 1
    first_handoff = result["handoffs"][0]
    assert first_handoff.get("source_repo") == "upstream"
    assert first_handoff.get("target_repo") == "downstream"

    # Persisted state file should also reflect self_heal and handoffs.
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert "self_heal" in persisted
    assert "handoffs" in persisted


def test_fast_boot_watchdog_wired_into_stuck_swarm_detector(tmp_path: Path) -> None:
    """StuckSwarmDetector.run_once populates last_boot_stall_report via scan_boot_stalls."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    # Write a minimal active shift card older than the stall threshold.
    now = time.time()
    card = {
        "conversation_id": "test-boot-cid-001",
        "slot": "l2-test",
        "state": "IDLE",
        "created_at": now - 600.0,
        "updated_at": now - 600.0,
    }
    (shifts_dir / "test-boot-cid-001.json").write_text(json.dumps(card), encoding="utf-8")

    detector = StuckSwarmDetector(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        clock=lambda: now,
        nudge_threshold_sec=120.0,
        escalate_threshold_sec=240.0,
    )
    detector.sweep(check_prs=False)

    report = detector.last_boot_stall_report
    assert report is not None
    assert report.scanned_count == 1
    assert report.stalled_count == 1
    assert report.directives[0].conversation_id == "test-boot-cid-001"
    assert report.directives[0].action == "restart"


def test_autonomic_feedback_wired_into_auto_ingest(tmp_path: Path) -> None:
    """auto_ingest_closeout_memory invokes run_autonomic_feedback(read_only=True)."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    deliverable = tmp_path / "deliverable.md"
    deliverable.write_text("# Summary\n\n- deferred: follow-up check on wiring\n", encoding="utf-8")

    result = auto_ingest_closeout_memory(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        deliverable_path=deliverable,
        done_data={
            "summary": "Verified Shift-12 live wiring closeout",
            "merged": True,
        },
    )

    assert "autonomic_feedback_error" not in result
    assert "autonomic_feedback_trend" in result
    assert "autonomic_feedback_clusters" in result
    assert isinstance(result["autonomic_feedback_clusters"], int)
