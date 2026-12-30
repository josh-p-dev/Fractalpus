"""Integration tests for unified MultiSeatWorkflowOrchestrator + GhostHandsFabricRuntime (P55).

Live runtime & entrypoint coverage:
- 120-seat concurrent DAG orchestration with zero invented concurrency caps.
- Shared world-state delta broadcast & cross-seat consumption with Merkle proofs.
- Disjoint app/window lease coordination with zero focus theft.
- Automatic seat-fault recovery, fallback reassignment, fault isolation, and
  Canon Law 1 fail-closed enforcement (InputPurityViolation & DesktopIsolationError).
- Backwards-compatible default_multiseat_workflow() execution via create_unified_orchestrator().
"""

from __future__ import annotations

import hashlib
import threading
from typing import Any

import pytest

from fractalpus.ghost_hands.fabric_runtime_wiring import (
    GhostHandsFabricRuntime,
    derive_dynamic_seat_concurrency,
)
from fractalpus.ghost_hands.input_purity_gate import InputPurityViolation
from fractalpus.ghost_hands.multiseat_orchestrator import (
    DesktopIsolationError,
    MultiSeatWorkflowOrchestrator,
    SeatRecoveryPolicy,
    SeatSpec,
    WorkflowDAG,
    WorkflowNode,
    create_unified_orchestrator,
    default_multiseat_workflow,
)
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hardware_receipt(
    node: WorkflowNode,
    consumed: dict[str, Any],
    *,
    desktop_1_interference: int = 0,
    dirty_tiles: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    backend = node.seat.input_backend
    return {
        "ok": True,
        "node_id": node.node_id,
        "seat_id": node.seat.seat_id,
        "role": node.seat.role,
        "display": node.seat.display,
        "desktop_id": node.seat.desktop_id,
        "container_namespace": node.seat.container_namespace,
        "desktop_1_interference": desktop_1_interference,
        "hardware_input_events": [
            {"action": "mouse_move", "backend": backend, "x": 160, "y": 120},
            {"action": "mouse_click", "backend": backend, "button": "left"},
            {"action": "key_press", "backend": backend, "key": "Return"},
        ],
        "pre_capture_sha256": _sha256(f"pre:{node.node_id}:{node.seat.seat_id}"),
        "post_capture_sha256": _sha256(f"post:{node.node_id}:{node.seat.seat_id}:{len(consumed)}"),
        "pixel_delta": 0.125,
        "dirty_tiles": dirty_tiles
        or [{"tile_id": f"{node.seat.seat_id}:tile0", "hash": _sha256(node.node_id)[:16]}],
    }


def _make_seat(
    idx: int,
    *,
    role: str = "browser",
    hwnd: str | None = None,
    app_target: str | None = None,
    profile_dir: str | None = None,
    backend: str = "xdotool_xtest",
) -> SeatSpec:
    return SeatSpec(
        seat_id=f"seat-{idx:03d}",
        role=role,
        display=f":{200 + idx}",
        desktop_id=f"desktop-seat-{idx:03d}",
        container_namespace=f"gh-ns-{idx:03d}",
        input_backend=backend,
        app_target=app_target if app_target is not None else f"app-target-{idx:03d}",
        hwnd=hwnd if hwnd is not None else f"0x{0x1000 + idx:04X}",
        profile_dir=profile_dir if profile_dir is not None else f"/profiles/seat-{idx:03d}",
    )


def test_multiseat_orchestration_at_scale_120_seats() -> None:
    """120 concurrent logical seats run cleanly with dynamic headroom and zero invented caps."""
    roles = ("browser", "blender", "audio_daw", "creative", "audio")
    backends = ("xdotool_xtest", "uinput")
    nodes = tuple(
        WorkflowNode(
            node_id=f"node-{i:03d}",
            seat=_make_seat(
                i,
                role=roles[i % len(roles)],
                backend=backends[i % len(backends)],
            ),
            action_summary=f"Execute isolated hardware-input action on seat {i:03d}",
            atlas_publish_key=f"scale/node-{i:03d}",
        )
        for i in range(120)
    )
    dag = WorkflowDAG(workflow_id="p55-scale-120", nodes=nodes)

    orch = create_unified_orchestrator(force_fallback=True)
    assert orch.fabric_runtime is not None
    try:
        result = orch.run(dag)
        assert result.ok is True
        assert len(result.node_results) == 120
        assert result.receipt_chain.verify_chain() is True
        assert result.desktop_1_interference_total == 0
        assert result.world_delta_version >= 120
        assert bool(result.world_merkle_root) is True
        assert derive_dynamic_seat_concurrency()["invented_cap"] is False
        assert orch.fabric_runtime.status()["active_lease_count"] == 0
    finally:
        orch.fabric_runtime.close()


def test_shared_world_state_delta_broadcast_and_cross_seat_consumption() -> None:
    """Wave 1 seats publish visual/semantic deltas; subscribers and Wave 2 seats consume them."""
    broadcasts: list[dict[str, Any]] = []
    broadcast_lock = threading.Lock()
    wave2_observed: dict[str, dict[str, Any]] = {}
    obs_lock = threading.Lock()

    def _subscriber(delta: dict[str, Any]) -> None:
        with broadcast_lock:
            broadcasts.append(delta)

    def _executor(
        node: WorkflowNode,
        _fabric: SharedWorldStateFabric,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        if node.node_id.startswith("wave2-"):
            with obs_lock:
                wave2_observed[node.node_id] = {
                    "seat_id": node.seat.seat_id,
                    "deltas": list(consumed.get("__world_deltas__", [])),
                    "merkle_root": consumed.get("__world_merkle_root__", ""),
                }
        return _hardware_receipt(
            node,
            consumed,
            dirty_tiles=[
                {"tile_id": f"{node.node_id}:vis", "hash": _sha256(f"vis:{node.node_id}")[:16]}
            ],
        )

    wave1_seats = [_make_seat(i, role="browser") for i in range(1, 4)]
    wave2_seats = [_make_seat(i, role="blender", backend="uinput") for i in range(4, 6)]

    wave1_nodes = tuple(
        WorkflowNode(
            node_id=f"wave1-{idx}",
            seat=seat,
            atlas_publish_key=f"wave1/out-{idx}",
        )
        for idx, seat in enumerate(wave1_seats, start=1)
    )
    wave1_ids = tuple(n.node_id for n in wave1_nodes)
    wave2_nodes = tuple(
        WorkflowNode(
            node_id=f"wave2-{idx}",
            seat=seat,
            depends_on=wave1_ids,
            atlas_consume_keys=tuple(f"wave1/out-{j}" for j in range(1, 4)),
            atlas_publish_key=f"wave2/out-{idx}",
        )
        for idx, seat in enumerate(wave2_seats, start=1)
    )
    dag = WorkflowDAG(workflow_id="p55-world-delta-broadcast", nodes=wave1_nodes + wave2_nodes)

    orch = create_unified_orchestrator(force_fallback=True, seat_executor=_executor)
    assert orch.fabric_runtime is not None
    try:
        orch.fabric_runtime.subscribe_world_deltas("p55-test-subscriber", _subscriber)
        result = orch.run(dag)

        assert result.ok is True
        assert result.receipt_chain.verify_chain() is True
        assert len(broadcasts) == 5
        versions = [int(b["version"]) for b in broadcasts]
        assert versions == sorted(versions)
        assert all(bool(b.get("merkle_root")) and b.get("proof_verified") is True for b in broadcasts)

        wave1_seat_ids = {s.seat_id for s in wave1_seats}
        for nid in ("wave2-1", "wave2-2"):
            obs = wave2_observed[nid]
            assert bool(obs["merkle_root"]) is True
            seen_seat_ids = {d["seat_id"] for d in obs["deltas"]}
            assert wave1_seat_ids.issubset(seen_seat_ids)
            assert obs["seat_id"] not in seen_seat_ids

        snap = orch.fabric_runtime.world_snapshot()
        assert snap["ok"] is True
        assert snap["seat_count"] == 5
        assert snap["version"] >= 5
        assert bool(snap["merkle_root"]) is True
        assert orch.fabric_runtime.unsubscribe_world_deltas("p55-test-subscriber") is True
    finally:
        orch.fabric_runtime.close()


def test_overlapping_hwnd_lease_conflict_without_focus_theft() -> None:
    """Two concurrent seats targeting the same hwnd conflict cleanly without focus theft."""
    runtime = GhostHandsFabricRuntime(force_fallback=True)
    try:
        first = runtime.acquire_seat(
            agent_id="agent-a",
            seat_id="seat-conflict-a",
            hwnd="0xSHARED_HWND",
            profile_dir="/profiles/a",
        )
        assert first["ok"] is True

        second = runtime.acquire_seat(
            agent_id="agent-b",
            seat_id="seat-conflict-b",
            hwnd="0xSHARED_HWND",
            profile_dir="/profiles/b",
        )
        assert second["ok"] is False
        assert second["status"] == "LEASE_CONFLICT"

        token = str((first.get("lease") or {}).get("lease_token", ""))
        runtime.release_seat(token, "agent-a")
        assert runtime.status()["active_lease_count"] == 0

        # Also verify through MultiSeatWorkflowOrchestrator with concurrent execution.
        holder_entered = threading.Event()
        release_holder = threading.Event()

        def _holding_executor(
            node: WorkflowNode,
            _fabric: SharedWorldStateFabric,
            consumed: dict[str, Any],
        ) -> dict[str, Any]:
            if node.node_id == "holder":
                holder_entered.set()
                release_holder.wait(timeout=2.0)
            return _hardware_receipt(node, consumed)

        orch = MultiSeatWorkflowOrchestrator(
            fabric_runtime=runtime,
            recovery_policy=None,
            seat_executor=_holding_executor,
            headroom_provider=lambda _n: 2,
        )
        dag = WorkflowDAG(
            workflow_id="p55-hwnd-conflict",
            nodes=(
                WorkflowNode(
                    node_id="holder",
                    seat=_make_seat(10, hwnd="0xCONFLICT99", app_target="shared-app"),
                ),
                WorkflowNode(
                    node_id="contender",
                    seat=_make_seat(11, hwnd="0xCONFLICT99", app_target="shared-app"),
                ),
            ),
        )

        # Ensure holder acquires first, then contender hits LEASE_CONFLICT while holder is active.
        def _release_soon() -> None:
            holder_entered.wait(timeout=2.0)
            threading.Event().wait(0.15)
            release_holder.set()

        t = threading.Thread(target=_release_soon, daemon=True)
        t.start()
        with pytest.raises(RuntimeError, match=r"(?i)lease conflict"):
            orch.run(dag)
        t.join(timeout=2.0)
        assert runtime.status()["active_lease_count"] == 0
    finally:
        runtime.close()


def test_disjoint_hwnd_app_target_seats_succeed_concurrently() -> None:
    """Concurrent seats on disjoint hwnd/app_target/seat_id run in parallel and release all leases."""
    seat_count = 4
    barrier = threading.Barrier(seat_count, timeout=5.0)

    def _concurrent_executor(
        node: WorkflowNode,
        _fabric: SharedWorldStateFabric,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        barrier.wait()
        return _hardware_receipt(node, consumed)

    dag = WorkflowDAG(
        workflow_id="p55-disjoint-concurrent",
        nodes=tuple(
            WorkflowNode(
                node_id=f"disjoint-{i}",
                seat=_make_seat(30 + i),
            )
            for i in range(seat_count)
        ),
    )

    orch = create_unified_orchestrator(
        force_fallback=True,
        seat_executor=_concurrent_executor,
        headroom_provider=lambda _n: seat_count,
    )
    assert orch.fabric_runtime is not None
    try:
        result = orch.run(dag)
        assert result.ok is True
        assert len(result.node_results) == seat_count
        assert result.desktop_1_interference_total == 0
        assert result.receipt_chain.verify_chain() is True
        assert orch.fabric_runtime.status()["active_lease_count"] == 0
    finally:
        orch.fabric_runtime.close()


def test_transient_fault_recovery_and_fallback_seat_reassignment() -> None:
    """Transient seat failure reclaims leases, reassigns to fallback seat, and succeeds."""
    flaky_attempts = 0
    attempt_lock = threading.Lock()
    fallback_seat = _make_seat(99, role="browser")

    def _executor(
        node: WorkflowNode,
        _fabric: SharedWorldStateFabric,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        nonlocal flaky_attempts
        if node.node_id == "flaky-node":
            with attempt_lock:
                flaky_attempts += 1
                current = flaky_attempts
            if current == 1:
                raise RuntimeError("transient seat disconnect")
        return _hardware_receipt(node, consumed)

    def _fallback_provider(_node: WorkflowNode, _attempt: int) -> SeatSpec:
        return fallback_seat

    dag = WorkflowDAG(
        workflow_id="p55-transient-recovery",
        nodes=(
            WorkflowNode(node_id="flaky-node", seat=_make_seat(50, role="browser")),
            WorkflowNode(node_id="sibling-node", seat=_make_seat(51, role="blender", backend="uinput")),
        ),
    )

    orch = create_unified_orchestrator(
        force_fallback=True,
        recovery_policy=SeatRecoveryPolicy(max_retries=2, isolate_on_failure=True),
        seat_executor=_executor,
        fallback_seat_provider=_fallback_provider,
    )
    assert orch.fabric_runtime is not None
    try:
        result = orch.run(dag)
        assert result.ok is True
        assert len(result.node_results) == 2
        assert result.node_results["flaky-node"].seat_id == fallback_seat.seat_id
        assert len(result.fault_records) >= 1
        assert any(
            rec.node_id == "flaky-node"
            and rec.recovered is True
            and rec.reassigned_seat_id == fallback_seat.seat_id
            for rec in result.fault_records
        )
        assert result.receipt_chain.verify_chain() is True
        assert orch.fabric_runtime.status()["active_lease_count"] == 0
    finally:
        orch.fabric_runtime.close()


def test_unrecoverable_fault_isolation_and_sibling_completion() -> None:
    """Permanent seat fault is isolated, its dependent is skipped, and healthy siblings complete."""

    def _executor(
        node: WorkflowNode,
        _fabric: SharedWorldStateFabric,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        if node.node_id == "broken-node":
            raise RuntimeError("unrecoverable seat crash")
        return _hardware_receipt(node, consumed)

    dag = WorkflowDAG(
        workflow_id="p55-fault-isolation",
        nodes=(
            WorkflowNode(node_id="broken-node", seat=_make_seat(60, role="browser")),
            WorkflowNode(
                node_id="dependent-of-broken",
                seat=_make_seat(61, role="creative"),
                depends_on=("broken-node",),
            ),
            WorkflowNode(node_id="healthy-sibling-1", seat=_make_seat(62, role="blender", backend="uinput")),
            WorkflowNode(node_id="healthy-sibling-2", seat=_make_seat(63, role="audio_daw")),
        ),
    )

    orch = create_unified_orchestrator(
        force_fallback=True,
        recovery_policy=SeatRecoveryPolicy(max_retries=1, isolate_on_failure=True),
        seat_executor=_executor,
    )
    assert orch.fabric_runtime is not None
    try:
        result = orch.run(dag)
        assert result.ok is False
        assert "broken-node" in result.faulted_nodes
        assert "dependent-of-broken" not in result.node_results
        assert "healthy-sibling-1" in result.node_results
        assert "healthy-sibling-2" in result.node_results
        assert result.world_delta_version >= 2
        assert result.receipt_chain.verify_chain() is True
        assert orch.fabric_runtime.status()["active_lease_count"] == 0
        assert orch.fabric_runtime.seat_fault_summary()["total_faults"] >= 1
    finally:
        orch.fabric_runtime.close()


def test_canon_law_1_input_purity_violation_fails_closed_with_recovery() -> None:
    """InputPurityViolation MUST fail closed immediately even when recovery_policy is enabled."""

    def _hollowing_executor(
        node: WorkflowNode,
        _fabric: SharedWorldStateFabric,
        _consumed: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "node_id": node.node_id,
            "seat_id": node.seat.seat_id,
            "desktop_1_interference": 0,
            "hardware_input_events": [
                {"action": "click", "backend": "playwright_dom_click", "selector": "#submit"},
            ],
            "pre_capture_sha256": _sha256("pre"),
            "post_capture_sha256": _sha256("post"),
            "pixel_delta": 0.1,
        }

    dag = WorkflowDAG(
        workflow_id="p55-purity-fail-closed",
        nodes=(WorkflowNode(node_id="hollow-node", seat=_make_seat(70, role="browser")),),
    )

    orch = create_unified_orchestrator(
        force_fallback=True,
        recovery_policy=SeatRecoveryPolicy(max_retries=2, isolate_on_failure=True),
        seat_executor=_hollowing_executor,
    )
    assert orch.fabric_runtime is not None
    try:
        with pytest.raises(InputPurityViolation):
            orch.run(dag)
        assert orch.fabric_runtime.status()["active_lease_count"] == 0
    finally:
        orch.fabric_runtime.close()


def test_canon_law_1_desktop_isolation_error_fails_closed_with_recovery() -> None:
    """Non-zero desktop_1_interference MUST fail closed immediately even with recovery_policy."""

    def _interfering_executor(
        node: WorkflowNode,
        _fabric: SharedWorldStateFabric,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        return _hardware_receipt(node, consumed, desktop_1_interference=1)

    dag = WorkflowDAG(
        workflow_id="p55-desktop-isolation-fail-closed",
        nodes=(WorkflowNode(node_id="interfering-node", seat=_make_seat(71, role="browser")),),
    )

    orch = create_unified_orchestrator(
        force_fallback=True,
        recovery_policy=SeatRecoveryPolicy(max_retries=2, isolate_on_failure=True),
        seat_executor=_interfering_executor,
    )
    assert orch.fabric_runtime is not None
    try:
        with pytest.raises(DesktopIsolationError):
            orch.run(dag)
        assert orch.fabric_runtime.status()["active_lease_count"] == 0
    finally:
        orch.fabric_runtime.close()


def test_default_multiseat_workflow_via_unified_orchestrator() -> None:
    """default_multiseat_workflow() runs end-to-end through create_unified_orchestrator()."""
    dag = default_multiseat_workflow()
    orch = create_unified_orchestrator(force_fallback=True)
    assert orch.fabric_runtime is not None
    try:
        result = orch.run(dag)
        assert result.ok is True
        assert len(result.node_results) == 4
        assert result.receipt_chain.verify_chain() is True
        assert result.desktop_1_interference_total == 0
        assert result.world_delta_version >= 4
        assert bool(result.world_merkle_root) is True
        assert orch.fabric_runtime.status()["active_lease_count"] == 0
    finally:
        orch.fabric_runtime.close()
