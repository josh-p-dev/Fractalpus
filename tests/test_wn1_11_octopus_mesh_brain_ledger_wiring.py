"""Behavioral wiring tests for WN1-11 (octopus_ledger, octopus_mesh, octopus_brain)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import fractalpus.octopus_brain as octopus_brain
import fractalpus.octopus_ledger as octopus_ledger
import fractalpus.octopus_mesh as octopus_mesh
from fractalpus.octopus_brain.cycle import (
    arm_self_tooling_cycle_session_start,
    run_self_tooling_cycle,
)
from fractalpus.octopus_brain.ledger import (
    emit_brain_ledger_decision_effect,
    emit_organ_event as brain_emit_organ_event,
    read_ledger_events as brain_read_ledger_events,
    record_organ_result,
)
from fractalpus.octopus_brain.promote_gate import (
    execute_promoted_tool,
    rollback_promotion,
    shadow_verify_and_promote,
)
from fractalpus.octopus_ledger.census import run_organ_census
from fractalpus.octopus_ledger.emitter import (
    OrganInstrumentationSpan,
    emit_decision_effect,
    instrument_organ,
    read_ledger_events,
)
from fractalpus.octopus_mesh.eval_release_pipeline import (
    arm_eval_release_pipeline_session_start,
    run_live_probes_pipeline,
    run_polyglot_onboard,
    run_release_intelligence,
)
from fractalpus.octopus_mesh.ledger import (
    emit_mesh_ledger_decision_effect,
    emit_organ_receipt,
    summarize_mesh_ledger,
)
from fractalpus.octopus_mesh.neural_routing import (
    decide_quorum,
    route_task_neural,
)
from fractalpus.octopus_mesh.router import mesh_status, route_task
from fractalpus.octopus_mesh.wire_mesh import dispatch_wire_frame, roundtrip_wire_frame


def _init_ops(repo_root: Path) -> Path:
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    return ops_dir


def _events_for_organ(
    ops_dir: Path,
    organ_id: str,
    *,
    execution_id: str | None = None,
) -> list[dict[str, Any]]:
    events = [
        ev
        for ev in read_ledger_events(ops_dir=ops_dir)
        if ev.get("organ_id") == organ_id
    ]
    if execution_id is not None:
        events = [ev for ev in events if ev.get("execution_id") == execution_id]
    return events


def _assert_verified_effective_pair(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    consumer_id: str,
    activation_mechanism: str,
) -> dict[str, Any]:
    by_exec: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        exec_id = str(ev.get("execution_id") or "")
        by_exec.setdefault(exec_id, []).append(ev)

    matched_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for pair in by_exec.values():
        stages = [ev.get("event_type") for ev in pair]
        if stages == ["invoked", "effective"]:
            matched_pairs.append((pair[0], pair[1]))

    assert matched_pairs, f"Expected invoked+effective pair for {organ_id}, got: {events}"
    inv_ev, eff_ev = matched_pairs[-1]
    assert inv_ev["execution_id"] == eff_ev["execution_id"]
    assert inv_ev["provenance"] == "live_execution"
    assert eff_ev["provenance"] == "live_execution"

    eff_detail = eff_ev["detail"]
    assert eff_detail["decision_effect_state"] == "EFFECTIVE"
    assert eff_detail["operational_credit"] == 1.0

    contract = eff_detail["decision_contract"]
    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["producer_id"] == organ_id
    assert contract["identified_consumer"] == consumer_id
    assert contract["activation_mechanism"] == activation_mechanism
    assert contract["identified_consumer"] != contract["producer_id"]

    effect = eff_detail["decision_effect"]
    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["producer_id"] == organ_id
    assert effect["claimed_state"] == "EFFECTIVE"
    assert effect["provenance"] == "live_execution"
    assert effect["crash_count"] == 0
    assert effect["behavioral_delta"]["changed"] is True

    inv_detail = inv_ev["detail"]
    assert inv_detail["decision_effect_state"] == "INVOKED"
    assert inv_detail["operational_credit"] == 0.0
    return eff_ev


def _assert_no_verified_effective(events: list[dict[str, Any]]) -> None:
    assert events, "Expected at least one ledger record"
    for ev in events:
        assert ev.get("event_type") != "effective"
        detail = ev.get("detail") or {}
        assert detail.get("decision_effect_state") != "EFFECTIVE"
        assert float(detail.get("operational_credit", 0.0)) == 0.0


# ---------------------------------------------------------------------------
# 1. fractalpus.octopus_ledger (emitter.py & __init__.py)
# ---------------------------------------------------------------------------


def test_octopus_ledger_public_reexports() -> None:
    assert callable(octopus_ledger.emit_decision_effect)
    assert callable(octopus_ledger.run_organ_census)
    assert callable(octopus_ledger.format_census_digest)
    assert octopus_ledger.ORGAN_STATUSES
    assert "emit_decision_effect" in octopus_ledger.__all__
    assert "run_organ_census" in octopus_ledger.__all__
    assert "format_census_digest" in octopus_ledger.__all__
    assert "ORGAN_STATUSES" in octopus_ledger.__all__


def test_emit_decision_effect_writes_verified_atomic_pair(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    res = emit_decision_effect(
        "fractalpus.example.producer",
        consumer_id="runtime.example_consumer",
        activation_mechanism="runtime:example_triggered",
        before="idle",
        after="applied",
        receipt_id="rcpt-1",
        phase="runtime",
        effective=True,
        crashed=False,
        provenance="live_execution",
        ops_dir=ops_dir,
        execution_id="exec-emitter-ok",
    )
    assert res is not None
    events = _events_for_organ(
        ops_dir,
        "fractalpus.example.producer",
        execution_id="exec-emitter-ok",
    )
    _assert_verified_effective_pair(
        events,
        organ_id="fractalpus.example.producer",
        consumer_id="runtime.example_consumer",
        activation_mechanism="runtime:example_triggered",
    )
    assert all("stage" in ev and ev["stage"] == ev["event_type"] for ev in events)


@pytest.mark.parametrize(
    ("case_name", "kwargs"),
    [
        ("crashed", {"crashed": True, "effective": True, "provenance": "live_execution"}),
        ("dry_run", {"crashed": False, "effective": True, "provenance": "dry_run"}),
        ("not_effective", {"crashed": False, "effective": False, "provenance": "live_execution"}),
        ("self_certified", {"crashed": False, "effective": True, "provenance": "live_execution", "consumer_id": "fractalpus.example.downgrade"}),
    ],
)
def test_emit_decision_effect_fail_closed_downgrade(
    tmp_path: Path,
    case_name: str,
    kwargs: dict[str, Any],
) -> None:
    ops_dir = _init_ops(tmp_path)
    organ_id = "fractalpus.example.downgrade"
    consumer_id = kwargs.pop("consumer_id", "runtime.distinct_consumer")
    exec_id = f"exec-downgrade-{case_name}"
    emit_decision_effect(
        organ_id,
        consumer_id=consumer_id,
        activation_mechanism="runtime:downgrade_check",
        before="before",
        after="after",
        receipt_id=exec_id,
        ops_dir=ops_dir,
        execution_id=exec_id,
        **kwargs,
    )
    events = _events_for_organ(ops_dir, organ_id, execution_id=exec_id)
    _assert_no_verified_effective(events)


def test_instrument_organ_and_span_pass_decision_contract_effect(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    organ_id = "fractalpus.example.span_organ"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": "runtime.span_consumer",
        "activation_mechanism": "runtime:span_invoked",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": True,
            "before": "raw",
            "after": "transformed",
            "receipt_id": "span-rcpt-1",
        },
    }

    with instrument_organ(
        organ_id,
        phase="runtime",
        ops_dir=ops_dir,
        decision_contract=contract,
        decision_effect=effect,
    ) as span:
        assert isinstance(span, OrganInstrumentationSpan)
        span.mark_effective()

    events = _events_for_organ(ops_dir, organ_id, execution_id=span.execution_id)
    _assert_verified_effective_pair(
        events,
        organ_id=organ_id,
        consumer_id="runtime.span_consumer",
        activation_mechanism="runtime:span_invoked",
    )


# ---------------------------------------------------------------------------
# 2. fractalpus.octopus_ledger.census
# ---------------------------------------------------------------------------


def test_run_organ_census_default_readonly_and_opt_in_receipt_with_pillar4(
    tmp_path: Path,
) -> None:
    ops_dir = _init_ops(tmp_path)
    pkg = tmp_path / "fractalpus"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "idle_organ.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")

    # Finding 5: default emit_receipt=False must not mutate persistent ledger.
    readonly_report = run_organ_census(tmp_path)
    assert readonly_report["counts"]["total"] >= 1
    assert not (ops_dir / "capability_ledger.jsonl").exists()

    report = run_organ_census(tmp_path, emit_receipt=True)
    assert report["counts"]["total"] >= 1

    idle_organs = [row for row in report["organs"] if row["invoked"] == 0]
    assert idle_organs
    for row in idle_organs:
        assert row["inactivity_classification"] in {"UNREALIZED_POTENTIAL", "INTEGRATION_GAP"}
        assert row["compost_eligible"] is False
        assert row["operational_credit"] == 0.0

    census_events = _events_for_organ(ops_dir, "fractalpus.octopus_ledger.census")
    _assert_verified_effective_pair(
        census_events,
        organ_id="fractalpus.octopus_ledger.census",
        consumer_id="session_start.organ_census_consumer",
        activation_mechanism="session_start:organ_census_completed",
    )


# ---------------------------------------------------------------------------
# 3. fractalpus.octopus_mesh (eval_release_pipeline.py & __init__.py)
# ---------------------------------------------------------------------------


def test_octopus_mesh_public_reexports() -> None:
    assert callable(octopus_mesh.arm_eval_release_pipeline_session_start)
    assert callable(octopus_mesh.emit_organ_receipt)
    assert callable(octopus_mesh.summarize_mesh_ledger)
    assert "arm_eval_release_pipeline_session_start" in octopus_mesh.__all__


def test_eval_release_pipeline_arm_and_invocations(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")

    armed = arm_eval_release_pipeline_session_start(repo_root=tmp_path)
    assert armed["ok"] is True
    assert armed["armed"] is True

    arm_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.eval_release_pipeline",
        execution_id=armed["execution_id"],
    )
    _assert_verified_effective_pair(
        arm_events,
        organ_id="fractalpus.octopus_mesh.eval_release_pipeline",
        consumer_id="session_start.eval_release_consumer",
        activation_mechanism="session_start:eval_release_pipeline.session_start.arm",
    )

    onboard_default = run_polyglot_onboard(tmp_path, repo_root=tmp_path)
    assert onboard_default["ok"] is True
    assert (
        _events_for_organ(
            ops_dir,
            "fractalpus.octopus_mesh.eval_release_pipeline",
            execution_id=f"{onboard_default['execution_id']}:decision_effect",
        )
        == []
    )

    onboard = run_polyglot_onboard(
        tmp_path,
        repo_root=tmp_path,
        options={"emit_pipeline_receipt": True},
    )
    assert onboard["ok"] is True
    onboard_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.eval_release_pipeline",
        execution_id=f"{onboard['execution_id']}:decision_effect",
    )
    _assert_no_verified_effective(onboard_events)

    rel_default = run_release_intelligence(
        {"version": "1.2.3", "commit_log": "feat: x"},
        repo_root=tmp_path,
    )
    assert rel_default["ok"] is True
    assert rel_default["outcome_label"] == "UNOBSERVED"
    assert (
        _events_for_organ(
            ops_dir,
            "fractalpus.octopus_mesh.eval_release_pipeline",
            execution_id=f"{rel_default['execution_id']}:decision_effect",
        )
        == []
    )

    rel = run_release_intelligence(
        {
            "version": "1.2.3",
            "commit_log": "feat: x",
            "emit_pipeline_receipt": True,
        },
        repo_root=tmp_path,
    )
    assert rel["ok"] is True
    assert rel["outcome_label"] == "UNOBSERVED"
    rel_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.eval_release_pipeline",
        execution_id=f"{rel['execution_id']}:decision_effect",
    )
    _assert_no_verified_effective(rel_events)


def test_eval_release_pipeline_empty_probes_no_effective_credit(tmp_path: Path) -> None:
    """Finding 1: empty/skipped live probes must emit zero effective credit."""
    ops_dir = _init_ops(tmp_path)
    res_default = run_live_probes_pipeline([], repo_root=tmp_path)
    assert res_default["execution_id"]
    assert (
        _events_for_organ(
            ops_dir,
            "fractalpus.octopus_mesh.eval_release_pipeline",
            execution_id=f"{res_default['execution_id']}:decision_effect",
        )
        == []
    )

    res = run_live_probes_pipeline(
        {"probe_ids": [], "emit_pipeline_receipt": True},
        repo_root=tmp_path,
    )
    assert res["execution_id"]
    probe_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.eval_release_pipeline",
        execution_id=f"{res['execution_id']}:decision_effect",
    )
    _assert_no_verified_effective(probe_events)


def test_eval_release_pipeline_dry_run_overrides_explicit_live_provenance(
    tmp_path: Path,
) -> None:
    """Finding 2: dry_run=True must take strict precedence over provenance='live_execution'."""
    ops_dir = _init_ops(tmp_path)
    res = run_release_intelligence(
        {
            "version": "1.2.3",
            "commit_log": "feat: dry-run override check",
            "dry_run": True,
            "provenance": "live_execution",
            "emit_pipeline_receipt": True,
        },
        repo_root=tmp_path,
    )
    assert res["execution_id"]
    dry_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.eval_release_pipeline",
        execution_id=f"{res['execution_id']}:decision_effect",
    )
    _assert_no_verified_effective(dry_events)
    assert all(ev.get("provenance") == "dry_run" for ev in dry_events)


# ---------------------------------------------------------------------------
# 4. fractalpus.octopus_mesh.ledger
# ---------------------------------------------------------------------------


def test_mesh_ledger_emit_and_summarize(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    receipt = emit_organ_receipt(
        tmp_path,
        capability_id="arena",
        effective=True,
        evidence={"passed": True},
    )
    assert receipt["effective"] is True
    assert receipt["events"]
    assert all(isinstance(ev.get("provenance"), str) for ev in receipt["events"])
    assert all(ev["provenance"] == "live_execution" for ev in receipt["events"])

    # Finding 3: single emit_organ_receipt preserves exact invoked/executed/effective rows
    # with stage key and inline DecisionEffectV1 metadata (no extra appended rows).
    raw_rows = read_ledger_events(ops_dir=ops_dir)
    assert [row["stage"] for row in raw_rows] == ["invoked", "executed", "effective"]
    eff_detail = raw_rows[-1]["detail"]
    assert eff_detail["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert eff_detail["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert eff_detail["decision_effect_state"] == "EFFECTIVE"
    assert eff_detail["operational_credit"] == 1.0

    # Dedicated on-demand helper emits the 2-event fractalpus.octopus_mesh.ledger record.
    emitted = emit_mesh_ledger_decision_effect(
        tmp_path,
        capability_id="arena",
        execution_id=receipt["execution_id"],
        effective=True,
        outcome_label="SOUND",
        ops_dir=ops_dir,
    )
    assert emitted is not None
    ledger_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.ledger",
        execution_id=f"{receipt['execution_id']}:mesh_ledger",
    )
    _assert_verified_effective_pair(
        ledger_events,
        organ_id="fractalpus.octopus_mesh.ledger",
        consumer_id="bus_pre_dispatch.mesh_ledger_consumer",
        activation_mechanism="bus_pre_dispatch:mesh_ledger_receipt_emitted",
    )

    summary = summarize_mesh_ledger(tmp_path)
    assert summary["total_invoked"] >= 1
    assert summary["total_effective"] >= 1
    assert "arena" in summary["capabilities"]
    assert summary["capabilities"]["arena"]["effective"] >= 1


# ---------------------------------------------------------------------------
# 5. fractalpus.octopus_mesh.neural_routing
# ---------------------------------------------------------------------------


def test_neural_routing_and_quorum_emit_verified_telemetry(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)

    routed = route_task_neural(
        {"task": "wire telemetry", "files": ["a.py"], "offline": True},
        repo_root=tmp_path,
    )
    assert routed["ok"] is True
    route_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.neural_routing",
        execution_id=f"{routed['execution_id']}:neural_routing_decision",
    )
    _assert_verified_effective_pair(
        route_events,
        organ_id="fractalpus.octopus_mesh.neural_routing",
        consumer_id="bus_pre_dispatch.neural_routing_consumer",
        activation_mechanism="bus_pre_dispatch:octopus_mesh.neural_routing.route_task_neural",
    )

    quorum = decide_quorum(
        {"proposal_id": "prop-1", "tier": "A", "min_voters": 2},
        [
            {"voter_id": "agent-a", "model_family": "alpha", "choice": "APPROVE"},
            {"voter_id": "agent-b", "model_family": "beta", "choice": "APPROVE"},
        ],
        repo_root=tmp_path,
    )
    assert quorum["ok"] is True
    assert quorum["approved"] is True
    quorum_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.neural_routing",
        execution_id=f"{quorum['execution_id']}:quorum_decision",
    )
    _assert_verified_effective_pair(
        quorum_events,
        organ_id="fractalpus.octopus_mesh.neural_routing",
        consumer_id="bus_pre_dispatch.neural_routing_consumer",
        activation_mechanism="bus_pre_dispatch:octopus_mesh.neural_routing.route_task_neural",
    )


# ---------------------------------------------------------------------------
# 6. fractalpus.octopus_mesh.router
# ---------------------------------------------------------------------------


def test_mesh_router_emits_telemetry_and_status_preserves_pillar4(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)

    routed = route_task(
        {"task": "route test", "files": ["a.py"], "offline": True},
        repo_root=tmp_path,
    )
    assert routed["ok"] is True

    router_events = _events_for_organ(ops_dir, "fractalpus.octopus_mesh.router")
    _assert_verified_effective_pair(
        router_events,
        organ_id="fractalpus.octopus_mesh.router",
        consumer_id="bus_pre_dispatch.mesh_router_consumer",
        activation_mechanism="bus_pre_dispatch:octopus_mesh.route_task.dispatched",
    )

    status = mesh_status(tmp_path)
    idle = [entry for entry in status["organs"].values() if entry["invoked"] == 0]
    assert idle
    for entry in idle:
        assert entry["inactivity_classification"] == "UNREALIZED_POTENTIAL"
        assert entry["compost_eligible"] is False


# ---------------------------------------------------------------------------
# 7. fractalpus.octopus_mesh.wire_mesh
# ---------------------------------------------------------------------------


def test_wire_mesh_dispatch_emits_telemetry_and_none_root_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _init_ops(tmp_path)
    res = dispatch_wire_frame(
        {"msg_type": "MESH_ROUTE", "entity_id": "task:1", "state_delta": {"ok": True}},
        repo_root=tmp_path,
    )
    assert res["ok"] is True
    wire_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.wire_mesh",
        execution_id=f"{res['execution_id']}:wire_dispatch_decision",
    )
    _assert_verified_effective_pair(
        wire_events,
        organ_id="fractalpus.octopus_mesh.wire_mesh",
        consumer_id="bus_pre_dispatch.wire_mesh_consumer",
        activation_mechanism="bus_pre_dispatch:octopus_mesh.wire_frame.dispatched",
    )

    isolated = tmp_path / "no_ops_root"
    isolated.mkdir()
    monkeypatch.chdir(isolated)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    res_none = dispatch_wire_frame(
        {"msg_type": "MESH_ROUTE", "entity_id": "task:2", "state_delta": {"ok": True}},
        repo_root=None,
    )
    assert res_none["ok"] is True
    assert not (isolated / ".ops").exists()


def test_wire_mesh_empty_frames_no_effective_credit(tmp_path: Path) -> None:
    """Finding 4: empty wire frame roundtrip/dispatch must not earn effective credit."""
    ops_dir = _init_ops(tmp_path)
    rt = roundtrip_wire_frame({}, repo_root=tmp_path)
    rt_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.wire_mesh",
        execution_id=f"{rt['execution_id']}:wire_roundtrip_decision",
    )
    _assert_no_verified_effective(rt_events)

    disp = dispatch_wire_frame({}, repo_root=tmp_path)
    disp_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_mesh.wire_mesh",
        execution_id=f"{disp['execution_id']}:wire_dispatch_decision",
    )
    _assert_no_verified_effective(disp_events)


# ---------------------------------------------------------------------------
# 8. fractalpus.octopus_brain (cycle.py, ledger.py, promote_gate.py, __init__.py)
# ---------------------------------------------------------------------------


def test_octopus_brain_public_reexports() -> None:
    for name in (
        "run_self_tooling_cycle",
        "emit_organ_event",
        "read_ledger_events",
        "summarize_organ_ledger",
        "shadow_verify_and_promote",
        "execute_promoted_tool",
        "rollback_promotion",
        "approve_tier_b_candidate",
    ):
        assert callable(getattr(octopus_brain, name))
        assert name in octopus_brain.__all__


def test_brain_cycle_emits_verified_telemetry_and_preserves_pillar4(tmp_path: Path) -> None:
    # Default run_self_tooling_cycle emits only organ rows (no cycle/promote_gate rows).
    default_root = tmp_path / "default_cycle"
    default_ops = _init_ops(default_root)
    default_report = run_self_tooling_cycle(default_root)
    assert default_report["execution_id"]
    assert (default_ops / "octopus_tools" / "last_cycle.json").is_file()
    assert _events_for_organ(default_ops, "fractalpus.octopus_brain.cycle") == []
    assert _events_for_organ(default_ops, "fractalpus.octopus_brain.promote_gate") == []
    default_rows = read_ledger_events(ops_dir=default_ops)
    assert default_rows
    assert all(
        row.get("organ_id")
        not in {
            "fractalpus.octopus_brain.cycle",
            "fractalpus.octopus_brain.promote_gate",
        }
        for row in default_rows
    )

    ops_dir = _init_ops(tmp_path)
    report = run_self_tooling_cycle(tmp_path, emit_cycle_receipt=True)
    assert report["execution_id"]
    # Finding 6: last_cycle.json must exist on disk when completion receipt is emitted.
    last_cycle_path = ops_dir / "octopus_tools" / "last_cycle.json"
    assert last_cycle_path.is_file()

    cycle_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_brain.cycle",
        execution_id=report["execution_id"],
    )
    _assert_verified_effective_pair(
        cycle_events,
        organ_id="fractalpus.octopus_brain.cycle",
        consumer_id="session_start.self_tooling_consumer",
        activation_mechanism="session_start:self_tooling_cycle_completed",
    )

    per_organ = report["utilization_summary"]["per_organ"]
    assert per_organ
    for entry in per_organ.values():
        assert entry["compost_eligible"] is False


def test_brain_cycle_session_start_arm_emits_verified_telemetry(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    armed = arm_self_tooling_cycle_session_start(tmp_path)
    assert armed["ok"] is True
    assert armed["armed"] is True
    assert armed["phase"] == "session_start"
    assert armed["consumer_id"] == "session_start.self_tooling_consumer"
    assert armed["activation_mechanism"] == "session_start:self_tooling_cycle_completed"
    assert armed["execution_id"]

    arm_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_brain.cycle",
        execution_id=armed["execution_id"],
    )
    _assert_verified_effective_pair(
        arm_events,
        organ_id="fractalpus.octopus_brain.cycle",
        consumer_id="session_start.self_tooling_consumer",
        activation_mechanism="session_start:self_tooling_cycle_completed",
    )
    assert all(ev.get("phase") == "session_start" for ev in arm_events)


def test_brain_cycle_fails_closed_without_completion_receipt_when_persist_fails(
    tmp_path: Path,
) -> None:
    """Finding 6: if last_cycle.json cannot be replaced, no completion receipt is emitted."""
    ops_dir = _init_ops(tmp_path)
    blocker = ops_dir / "octopus_tools" / "last_cycle.json"
    blocker.mkdir(parents=True, exist_ok=True)
    (blocker / "occupied.txt").write_text("cannot replace dir", encoding="utf-8")

    with pytest.raises(OSError):
        run_self_tooling_cycle(
            tmp_path,
            execution_id="exec-cycle-persist-fail",
            emit_cycle_receipt=True,
        )

    cycle_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_brain.cycle",
        execution_id="exec-cycle-persist-fail",
    )
    assert cycle_events == []


def test_brain_ledger_preserves_legacy_provenance_and_records_decision_effect(
    tmp_path: Path,
) -> None:
    ops_dir = _init_ops(tmp_path)
    legacy_ev = brain_emit_organ_event(
        tmp_path,
        capability_id="cognitive_profiler",
        state="invoked",
        execution_id="exec-legacy-prov",
        provenance="live",
    )
    assert legacy_ev["provenance"] == "live"
    legacy_meta_keys = (
        "decision_contract",
        "decision_effect",
        "decision_effect_state",
        "operational_credit",
    )
    assert all(k not in (legacy_ev.get("detail") or {}) for k in legacy_meta_keys)

    # Legacy provenance="live" (also the default on record_organ_result) preserves
    # "live" without injecting conflicting canonical DecisionEffectV1 metadata,
    # keeping parity with autophagy/runtime.py.
    legacy_count = record_organ_result(
        tmp_path,
        capability_id="cognitive_profiler",
        effective=True,
        execution_id="exec-brain-ledger-legacy",
        provenance="live",
    )
    assert legacy_count >= 1
    legacy_events = [
        ev
        for ev in brain_read_ledger_events(tmp_path)
        if ev.get("capability_id") == "cognitive_profiler"
        and ev.get("execution_id") == "exec-brain-ledger-legacy"
    ]
    assert [ev["stage"] for ev in legacy_events] == ["invoked", "effective"]
    assert all(ev["provenance"] == "live" for ev in legacy_events)
    for ev in legacy_events:
        detail = ev.get("detail") or {}
        assert all(k not in detail for k in legacy_meta_keys)

    # Canonical provenance="live_execution" emits inline DecisionContractV1 + DecisionEffectV1.
    count = record_organ_result(
        tmp_path,
        capability_id="cognitive_profiler",
        effective=True,
        execution_id="exec-brain-ledger-ok",
        provenance="live_execution",
    )
    assert count >= 1

    cap_events = [
        ev
        for ev in brain_read_ledger_events(tmp_path)
        if ev.get("capability_id") == "cognitive_profiler"
        and ev.get("execution_id") == "exec-brain-ledger-ok"
    ]
    assert [ev["stage"] for ev in cap_events] == ["invoked", "effective"]
    assert all(ev["provenance"] == "live_execution" for ev in cap_events)
    eff_detail = cap_events[-1]["detail"]
    assert eff_detail["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert eff_detail["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert eff_detail["decision_effect"]["provenance"] == "live_execution"
    assert eff_detail["decision_effect_state"] == "EFFECTIVE"
    assert eff_detail["operational_credit"] == 1.0

    # Dedicated on-demand helper emits the 2-event fractalpus.octopus_brain.ledger record.
    emitted = emit_brain_ledger_decision_effect(
        tmp_path,
        capability_id="cognitive_profiler",
        execution_id="exec-brain-ledger-ok",
        effective=True,
        ops_dir=ops_dir,
    )
    assert emitted is not None
    eff_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_brain.ledger",
        execution_id="exec-brain-ledger-ok",
    )
    _assert_verified_effective_pair(
        eff_events,
        organ_id="fractalpus.octopus_brain.ledger",
        consumer_id="octopus_brain.cycle_ledger_consumer",
        activation_mechanism="session_start:self_tooling_cycle_completed",
    )

    record_organ_result(
        tmp_path,
        capability_id="cognitive_profiler",
        effective=False,
        execution_id="exec-brain-ledger-inv",
    )
    inv_events = [
        ev
        for ev in read_ledger_events(ops_dir=ops_dir)
        if ev.get("capability_id") == "cognitive_profiler"
        and ev.get("execution_id") == "exec-brain-ledger-inv"
    ]
    _assert_no_verified_effective(inv_events)


def test_promote_gate_tier_a_execute_rollback_and_tier_b_pending(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)

    # emit_telemetry=False writes zero promote_gate events.
    silent_tier_a = {
        "candidate_id": "sort_lines_silent",
        "kind": "transform",
        "side_effects": "pure",
        "transform": "sort_lines",
        "sample_input": {"text": "b\na\nc\n"},
    }
    silent = shadow_verify_and_promote(
        silent_tier_a,
        tmp_path,
        execution_id="exec-promote-silent",
        emit_telemetry=False,
    )
    assert silent["status"] == "promoted"
    assert (
        _events_for_organ(
            ops_dir,
            "fractalpus.octopus_brain.promote_gate",
            execution_id="exec-promote-silent",
        )
        == []
    )

    # Tier-A pure sort_lines transform -> promoted (default emit_telemetry=True)
    tier_a = {
        "candidate_id": "sort_lines_demo",
        "kind": "transform",
        "side_effects": "pure",
        "transform": "sort_lines",
        "sample_input": {"text": "b\na\nc\n"},
    }
    promoted = shadow_verify_and_promote(
        tier_a,
        tmp_path,
        execution_id="exec-promote-a",
    )
    assert promoted["status"] == "promoted"
    promote_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_brain.promote_gate",
        execution_id="exec-promote-a",
    )
    _assert_verified_effective_pair(
        promote_events,
        organ_id="fractalpus.octopus_brain.promote_gate",
        consumer_id="octopus_brain.cycle_promotion_consumer",
        activation_mechanism="session_start:self_tooling_cycle_completed",
    )

    executed = execute_promoted_tool(
        "sort_lines_demo",
        tmp_path,
        inputs={"text": "z\na\nm\n"},
    )
    assert executed["status"] == "ok"

    rolled = rollback_promotion("sort_lines_demo", tmp_path)
    assert rolled["status"] == "rolled_back"

    # Tier-B candidate -> pending_approval (must NOT emit verified EFFECTIVE credit)
    tier_b = {
        "candidate_id": "net_fetch_demo",
        "kind": "tool",
        "description": "Fetch remote endpoint via curl",
        "side_effects": "network",
        "touches_network": True,
    }
    pending = shadow_verify_and_promote(
        tier_b,
        tmp_path,
        execution_id="exec-promote-b",
    )
    assert pending["status"] == "pending_approval"
    pending_events = _events_for_organ(
        ops_dir,
        "fractalpus.octopus_brain.promote_gate",
        execution_id="exec-promote-b",
    )
    _assert_no_verified_effective(pending_events)

    all_gate_events = _events_for_organ(ops_dir, "fractalpus.octopus_brain.promote_gate")
    exec_pairs = {
        str(ev["execution_id"])
        for ev in all_gate_events
        if ev.get("event_type") == "effective"
        and ev["detail"]["decision_effect_state"] == "EFFECTIVE"
    }
    assert "exec-promote-a" in exec_pairs
    assert "exec-promote-b" not in exec_pairs
    assert "exec-promote-silent" not in exec_pairs
    # Promote + execute + rollback each produce an effective pair with distinct execution IDs.
    assert len(exec_pairs) >= 3
