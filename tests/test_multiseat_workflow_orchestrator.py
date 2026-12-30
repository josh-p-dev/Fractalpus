"""Behavioral tests for the Multi-Seat Workflow DAG Orchestrator (P12-1 / #4945)."""

from __future__ import annotations

import argparse
import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
    assert_input_purity,
)
from fractalpus.ghost_hands.multiseat_orchestrator import (
    GENESIS_HASH,
    DesktopIsolationError,
    MultiSeatWorkflowOrchestrator,
    PurityReceiptChain,
    PurityReceiptLink,
    SeatSpec,
    WorkflowDAG,
    WorkflowNode,
    default_multiseat_workflow,
    validate_seat_isolation,
)
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_clean_receipt(node: WorkflowNode, **overrides: Any) -> dict[str, Any]:
    backend = node.seat.input_backend
    receipt: dict[str, Any] = {
        "ok": True,
        "node_id": node.node_id,
        "seat_id": node.seat.seat_id,
        "role": node.seat.role,
        "display": node.seat.display,
        "desktop_id": node.seat.desktop_id,
        "container_namespace": node.seat.container_namespace,
        "desktop_1_interference": 0,
        "hardware_input_events": [
            {"action": "mouse_move", "backend": backend, "x": 120, "y": 240},
            {"action": "mouse_click", "backend": backend, "button": "left"},
            {"action": "key_press", "backend": backend, "key": "Return"},
        ],
        "pre_capture_sha256": _sha256(f"pre:{node.node_id}"),
        "post_capture_sha256": _sha256(f"post:{node.node_id}"),
        "pixel_delta": 0.15,
    }
    receipt.update(overrides)
    return receipt


def _make_seat(
    seat_id: str,
    role: str,
    display: str,
    *,
    desktop_id: str | None = None,
    container_namespace: str | None = None,
    input_backend: str = "xdotool_xtest",
) -> SeatSpec:
    return SeatSpec(
        seat_id=seat_id,
        role=role,
        display=display,
        desktop_id=desktop_id if desktop_id is not None else seat_id,
        container_namespace=(
            container_namespace if container_namespace is not None else f"gh-{seat_id}"
        ),
        input_backend=input_backend,
    )


# ---------------------------------------------------------------------------
# 1. DAG scheduling: topological order, dependency edges, cycle/unknown rejection
# ---------------------------------------------------------------------------


def test_dag_waves_and_topological_order() -> None:
    dag = default_multiseat_workflow("topo-test")
    waves = dag.waves()
    assert len(waves) == 2
    wave0_ids = {n.node_id for n in waves[0]}
    wave1_ids = {n.node_id for n in waves[1]}
    assert wave0_ids == {"browser_cc0_fetch", "blender_scene_build", "audio_daw_mix"}
    assert wave1_ids == {"creative_final_composite"}

    orch = MultiSeatWorkflowOrchestrator(headroom_provider=lambda n: max(3, n))
    result = orch.run(dag)
    assert result.ok is True
    assert result.desktop_1_interference_total == 0
    order = result.execution_order
    assert set(order[:3]) == wave0_ids
    assert order[3] == "creative_final_composite"


def test_dag_rejects_cycle() -> None:
    s1 = _make_seat("s1", "browser", ":101")
    s2 = _make_seat("s2", "blender", ":102")
    dag = WorkflowDAG(
        workflow_id="cycle-dag",
        nodes=(
            WorkflowNode(node_id="a", seat=s1, depends_on=("b",)),
            WorkflowNode(node_id="b", seat=s2, depends_on=("a",)),
        ),
    )
    with pytest.raises(ValueError, match="Cycle detected"):
        dag.validate()


def test_dag_rejects_self_cycle() -> None:
    s1 = _make_seat("s1", "browser", ":101")
    dag = WorkflowDAG(
        workflow_id="self-cycle",
        nodes=(WorkflowNode(node_id="a", seat=s1, depends_on=("a",)),),
    )
    with pytest.raises(ValueError, match="cannot depend on itself"):
        dag.validate()


def test_dag_rejects_unknown_dependency() -> None:
    s1 = _make_seat("s1", "browser", ":101")
    dag = WorkflowDAG(
        workflow_id="unknown-dep",
        nodes=(WorkflowNode(node_id="a", seat=s1, depends_on=("missing_node",)),),
    )
    with pytest.raises(ValueError, match="unknown node 'missing_node'"):
        dag.validate()


def test_dag_rejects_empty_and_duplicate_ids() -> None:
    with pytest.raises(ValueError, match="at least one node"):
        WorkflowDAG(workflow_id="empty", nodes=()).validate()

    s1 = _make_seat("s1", "browser", ":101")
    with pytest.raises(ValueError, match="Duplicate node_id"):
        WorkflowDAG(
            workflow_id="dup",
            nodes=(
                WorkflowNode(node_id="same", seat=s1),
                WorkflowNode(node_id="same", seat=s1),
            ),
        ).validate()


# ---------------------------------------------------------------------------
# 2. Genuine concurrent fan-out across Browser + Blender + Audio DAW seats
# ---------------------------------------------------------------------------


def test_concurrent_fan_out_barrier_across_three_seats() -> None:
    dag = default_multiseat_workflow("parallel-barrier")
    barrier = threading.Barrier(3, timeout=5.0)
    entered_threads: list[str] = []
    lock = threading.Lock()
    wave0 = {"browser_cc0_fetch", "blender_scene_build", "audio_daw_mix"}

    def executor(
        node: WorkflowNode,
        fabric: SharedWorldStateFabric,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        if node.node_id in wave0:
            with lock:
                entered_threads.append(node.node_id)
            # Only passes if all 3 heterogeneous seats execute truly concurrently.
            barrier.wait()
            time.sleep(0.02)
        return _make_clean_receipt(node)

    orch = MultiSeatWorkflowOrchestrator(
        seat_executor=executor,
        headroom_provider=lambda n: max(3, n),
    )
    result = orch.run(dag)
    assert result.ok is True
    assert set(entered_threads) == wave0
    assert result.execution_order[-1] == "creative_final_composite"


# ---------------------------------------------------------------------------
# 3. SharedWorldStateFabric: lease acquisition/conflict/release & atlas I/O
# ---------------------------------------------------------------------------


def test_shared_world_state_leases_and_atlas() -> None:
    fabric = SharedWorldStateFabric(prefer_native=False)

    lease1 = fabric.acquire_lease(
        resource_kind="seat",
        resource_id="seat-blender-1",
        agent_id="node-a",
        ttl_ms=5_000,
    )
    assert lease1.ok is True
    assert lease1.lease is not None

    # Conflicting lease by another agent must fail closed.
    conflict = fabric.acquire_lease(
        resource_kind="seat",
        resource_id="seat-blender-1",
        agent_id="node-b",
        ttl_ms=5_000,
    )
    assert conflict.ok is False
    assert conflict.holder_agent_id == "node-a"

    # Releasing allows the second agent to acquire.
    released = fabric.release_lease(
        resource_kind="seat",
        resource_id="seat-blender-1",
        agent_id="node-a",
        lease_token=lease1.lease.lease_token,
    )
    assert released.ok is True

    lease2 = fabric.acquire_lease(
        resource_kind="seat",
        resource_id="seat-blender-1",
        agent_id="node-b",
        ttl_ms=5_000,
    )
    assert lease2.ok is True

    # Cross-seat atlas publish / consume.
    payload = json.dumps({"scene": "cube.blend", "frames": 24})
    fabric.put_atlas(
        key="scene/main",
        kind="blender",
        payload_json=payload,
        dirty_hash="abc123",
        author_agent_id="node-b",
        ttl_ms=10_000,
    )
    lookup = fabric.get_atlas("scene/main")
    assert lookup.ok is True
    assert lookup.entry is not None
    assert json.loads(lookup.entry.payload_json) == {"scene": "cube.blend", "frames": 24}


def test_orchestrator_publishes_and_consumes_atlas_across_seats() -> None:
    dag = default_multiseat_workflow("atlas-flow")
    observed_consumed: dict[str, list[str]] = {}

    def executor(
        node: WorkflowNode,
        fabric: SharedWorldStateFabric,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        observed_consumed[node.node_id] = sorted(consumed.keys())
        return _make_clean_receipt(node)

    orch = MultiSeatWorkflowOrchestrator(
        seat_executor=executor,
        headroom_provider=lambda n: max(3, n),
    )
    result = orch.run(dag)
    assert result.ok is True
    assert observed_consumed["creative_final_composite"] == [
        "assets/cc0_manifest",
        "audio/daw_mix",
        "scene/blender_stage",
    ]
    assert result.fabric_metrics.atlas_entries >= 4
    assert result.fabric_metrics.active_leases == 0


# ---------------------------------------------------------------------------
# 4. Tamper-evident SHA-256 PurityReceiptChain
# ---------------------------------------------------------------------------


def _build_valid_chain() -> PurityReceiptChain:
    chain = PurityReceiptChain()
    s1 = _make_seat("seat-1", "browser", ":101")
    n1 = WorkflowNode(node_id="n1", seat=s1)
    r1 = _make_clean_receipt(n1)
    v1 = assert_input_purity(r1)
    chain.append(
        node_id="n1",
        seat_id=s1.seat_id,
        role=s1.role,
        receipt_payload=r1,
        verdict=v1,
        desktop_1_interference=0,
    )
    s2 = _make_seat("seat-2", "blender", ":102", input_backend="uinput")
    n2 = WorkflowNode(node_id="n2", seat=s2)
    r2 = _make_clean_receipt(n2)
    v2 = assert_input_purity(r2)
    chain.append(
        node_id="n2",
        seat_id=s2.seat_id,
        role=s2.role,
        receipt_payload=r2,
        verdict=v2,
        desktop_1_interference=0,
    )
    return chain


def test_receipt_chain_valid_and_roundtrip(tmp_path: Path) -> None:
    chain = _build_valid_chain()
    assert chain.verify_chain() is True
    chain.assert_valid()
    assert chain.links[0].prev_hash == GENESIS_HASH
    assert chain.links[1].prev_hash == chain.links[0].receipt_sha256

    out = tmp_path / "receipts.json"
    chain.write_json(out)
    loaded = PurityReceiptChain.load_json(out)
    assert loaded.verify_chain() is True
    assert loaded.head_hash == chain.head_hash


def test_receipt_chain_detects_payload_tamper() -> None:
    chain = _build_valid_chain()
    data = chain.to_dict()
    data["links"][0]["payload"]["pixel_delta"] = 0.999
    tampered = PurityReceiptChain.from_dict(data)
    assert tampered.verify_chain() is False


def test_receipt_chain_detects_broken_prev_hash() -> None:
    chain = _build_valid_chain()
    data = chain.to_dict()
    data["links"][1]["prev_hash"] = "a" * 64
    tampered = PurityReceiptChain.from_dict(data)
    assert tampered.verify_chain() is False


def test_receipt_chain_detects_empty_or_missing_hash() -> None:
    chain = _build_valid_chain()
    data = chain.to_dict()
    data["links"][0]["receipt_sha256"] = ""
    tampered = PurityReceiptChain.from_dict(data)
    assert tampered.verify_chain() is False

    bad_link = PurityReceiptLink(
        seq=0,
        node_id="n1",
        seat_id="s1",
        role="browser",
        prev_hash=GENESIS_HASH,
        payload_sha256="not-a-hash",
        receipt_sha256="not-a-hash",
        verdict={"ok": True},
        desktop_1_interference=0,
        timestamp_utc="2026-01-01T00:00:00+00:00",
        payload={},
    )
    chain._links = [bad_link]
    assert chain.verify_chain() is False


# ---------------------------------------------------------------------------
# 5. Desktop-1 isolation enforcement
# ---------------------------------------------------------------------------


def test_desktop_1_targeting_rejected() -> None:
    with pytest.raises(DesktopIsolationError, match="forbidden primary desktop"):
        validate_seat_isolation(_make_seat("s1", "browser", ":101", desktop_id="desktop-1"))

    with pytest.raises(DesktopIsolationError, match="primary display ':0'"):
        validate_seat_isolation(_make_seat("s2", "blender", ":0", desktop_id="seat-2"))


def test_nonzero_desktop_1_interference_fails_closed() -> None:
    s1 = _make_seat("s1", "browser", ":101")
    dag = WorkflowDAG(workflow_id="interference-test", nodes=(WorkflowNode(node_id="n1", seat=s1),))

    def bad_executor(
        node: WorkflowNode,
        fabric: SharedWorldStateFabric,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        return _make_clean_receipt(node, desktop_1_interference=1)

    orch = MultiSeatWorkflowOrchestrator(seat_executor=bad_executor)
    with pytest.raises(DesktopIsolationError, match="desktop_1_interference=1"):
        orch.run(dag)


# ---------------------------------------------------------------------------
# 6. Canon Law 1 fail-closed exit 3 on banned hollowing shortcuts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "banned_token",
    [
        "blender --background",
        "bpy",
        "fluidsynth",
        "reaper -renderproject",
        "curl",
        "urllib",
        "Runtime.evaluate",
        "WM_SETTEXT",
    ],
)
def test_canon_law_1_blocks_banned_shortcuts_exit_3(banned_token: str) -> None:
    s1 = _make_seat("seat-1", "blender", ":102", input_backend="uinput")
    dag = WorkflowDAG(
        workflow_id=f"purity-fail-{banned_token[:6]}",
        nodes=(WorkflowNode(node_id="n1", seat=s1),),
    )

    def hollow_executor(
        node: WorkflowNode,
        fabric: SharedWorldStateFabric,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        return _make_clean_receipt(node, command=f"exec {banned_token}")

    orch = MultiSeatWorkflowOrchestrator(seat_executor=hollow_executor)
    with pytest.raises(InputPurityViolation) as exc_info:
        orch.run(dag)
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE == 3


# ---------------------------------------------------------------------------
# 7. CLI invocation tests (gh_orchestrate_cmd)
# ---------------------------------------------------------------------------


def _load_cli_module() -> Any:
    return pytest.importorskip("fractalpus.commands.gh_orchestrate_cmd")


def test_cli_plan_dry_run_run_and_verify_chain(tmp_path: Path, capsys: Any) -> None:
    mod = _load_cli_module()
    root = argparse.ArgumentParser()
    sub = root.add_subparsers()
    mod.register_parser(sub)

    receipt_file = tmp_path / "chain.json"

    # plan --json
    args_plan = root.parse_args(["gh-orchestrate", "--mode", "plan", "--json"])
    assert mod.cmd_gh_orchestrate(args_plan) == 0
    plan_out = json.loads(capsys.readouterr().out)
    assert plan_out["wave_count"] >= 2

    # dry-run --json
    args_dry = root.parse_args(["gh-orchestrate", "--mode", "dry-run", "--json"])
    assert mod.cmd_gh_orchestrate(args_dry) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["ok"] is True

    # run --receipt-out --json
    args_run = root.parse_args(
        ["gh-orchestrate", "--mode", "run", "--receipt-out", str(receipt_file), "--json"]
    )
    assert mod.cmd_gh_orchestrate(args_run) == 0
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["ok"] is True
    assert receipt_file.is_file()

    # verify-chain
    args_verify = root.parse_args(
        ["gh-orchestrate", "--verify-chain", str(receipt_file), "--json"]
    )
    assert mod.cmd_gh_orchestrate(args_verify) == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out.get("verified") is True or verify_out.get("ok") is True

    # status (human output)
    args_status = root.parse_args(
        ["gh-orchestrate", "--mode", "status", "--receipt-out", str(receipt_file)]
    )
    assert mod.cmd_gh_orchestrate(args_status) == 0
    assert capsys.readouterr().out.strip() != ""


def test_cli_returns_exit_3_on_purity_violation(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_cli_module()

    def _raise_purity(self: Any, dag: Any, **kwargs: Any) -> Any:
        s1 = _make_seat("seat-1", "blender", ":102", input_backend="uinput")
        n1 = WorkflowNode(node_id="n1", seat=s1)
        assert_input_purity(_make_clean_receipt(n1, command="blender --background"))

    monkeypatch.setattr(MultiSeatWorkflowOrchestrator, "run", _raise_purity)

    root = argparse.ArgumentParser()
    sub = root.add_subparsers()
    mod.register_parser(sub)
    args = root.parse_args(["gh-orchestrate", "--mode", "run"])
    rc = mod.cmd_gh_orchestrate(args)
    assert rc == 3
