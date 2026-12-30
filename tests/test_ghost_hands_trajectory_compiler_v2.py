"""Behavioral tests for Ghost Hands Trajectory-to-SmartScript $0 Compiler v2."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import fractalpus.ghost_hands as ghost_hands_pkg
from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands import (
    CompiledSmartScriptV2,
    ReplayParityReceipt,
    TrajectoryCompilerV2,
    compile_trajectory_v2,
    verify_trajectory_replay_v2,
)
from fractalpus.ghost_hands.trajectory_cells import (
    CellContext,
    CellRegistry,
    TrajectoryCell,
    get_cell,
    list_cells,
)
from fractalpus.ghost_hands.trajectory_cells.loop_synthesizer import LoopPolicy
from fractalpus.ghost_hands.trajectory_distiller import (
    TrajectoryDistiller,
    validate_smartscript_v2_pack,
)
from fractalpus.ghost_hands.trajectory_recorder import (
    TrajectoryRecord,
    TrajectoryRecorder,
)
from fractalpus.smartscripts.dag import DagPlan

_SECRET_PASSWORD = "s3cr3t-" + "p@ssw0rd-value-99"
_SECRET_API_KEY = "sk" + "-live-secret-key-" + "abcdef123456"


def _build_rich_trajectory() -> TrajectoryRecord:
    recorder = TrajectoryRecorder(name="login_and_update_profile", source="agent_verified")
    recorder.record_step(
        phase="act",
        action="navigate",
        url="https://example.com/users/42/settings?tab=billing&debug=true",
        expected_post_state={"url_loaded": True},
    )
    recorder.record_step(
        phase="act",
        action="type_text",
        selector="#email",
        input_name="email",
        value="alice@example.com",
        expected_post_state={"email_set": True},
    )
    recorder.record_step(
        phase="act",
        action="type_text",
        selector="#retry_count",
        input_name="retry_count",
        value=3,
        expected_post_state={"retry_count_set": True},
    )
    recorder.record_step(
        phase="act",
        action="set_toggle",
        selector="#enabled",
        input_name="enabled",
        value=True,
        expected_post_state={"enabled_set": True},
    )
    recorder.record_step(
        phase="act",
        action="type_text",
        selector="#org_primary",
        input_name="org_primary",
        value="acme-corp-shared",
        expected_post_state={"org_primary_set": True},
    )
    recorder.record_step(
        phase="act",
        action="type_text",
        selector="#org_confirm",
        input_name="org_confirm",
        value="acme-corp-shared",
        expected_post_state={"org_confirm_set": True},
    )
    recorder.record_step(
        phase="act",
        action="type_text",
        selector="#password",
        input_name="password",
        value=_SECRET_PASSWORD,
        is_secret=True,
        expected_post_state={"password_set": True},
    )
    recorder.record_step(
        phase="act",
        action="type_text",
        selector="#api_key",
        input_name="api_key",
        value=_SECRET_API_KEY,
        is_secret=True,
        expected_post_state={"api_key_set": True},
    )
    return recorder.build_record()


def _build_polling_trajectory() -> TrajectoryRecord:
    recorder = TrajectoryRecorder(name="poll_job_ready", source="agent_verified")
    for i in range(3):
        ready = i == 2
        recorder.record_step(
            phase="observe",
            action="observe",
            selector="#job-status",
            expected_post_state={"ready": ready},
        )
        recorder.record_step(
            phase="observe",
            action="check_state",
            selector="#job-status",
            expected_post_state={"ready": ready},
        )
    return recorder.build_record()


def _build_tier_b_trajectory() -> TrajectoryRecord:
    recorder = TrajectoryRecorder(name="checkout_flow", source="agent_verified")
    recorder.record_step(
        phase="act",
        action="navigate",
        url="https://shop.example.com/cart",
        expected_post_state={"cart_open": True},
    )
    recorder.record_step(
        phase="act",
        action="purchase",
        selector="#checkout-confirm-btn",
        expected_post_state={"purchased": True},
    )
    return recorder.build_record()


# ---------------------------------------------------------------------------
# 1. Dynamic cell discovery & registry
# ---------------------------------------------------------------------------


def test_dynamic_cell_discovery_and_priority_registry() -> None:
    discovered_ids = [cell.cell_id for cell in list_cells()]
    for expected in ("parameterizer", "loop_synthesizer", "jev_fallback_hook", "replay_verifier"):
        assert expected in discovered_ids
        resolved = get_cell(expected)
        assert resolved.cell_id == expected

    class _EarlyCustomCell(TrajectoryCell):
        cell_id = "early_custom"
        stage = "parameterize"
        priority = 1

        def apply(self, context: CellContext) -> CellContext:
            return context

    class _LateCustomCell(TrajectoryCell):
        cell_id = "late_custom"
        stage = "parameterize"
        priority = 50

        def apply(self, context: CellContext) -> CellContext:
            return context

    registry = CellRegistry()
    registry.register_cell(_LateCustomCell)
    registry.register_cell(_EarlyCustomCell)

    ordered = [c.cell_id for c in registry.list_cells(stage="parameterize")]
    assert ordered == ["early_custom", "late_custom"]
    assert registry.get_cell("early_custom").cell_id == "early_custom"


# ---------------------------------------------------------------------------
# 2. Compilation, parameterization, secret redaction, atomic write & exports
# ---------------------------------------------------------------------------


def test_compile_parameterizes_types_reuses_shared_and_redacts_secrets() -> None:
    record = _build_rich_trajectory()

    compiled_cls = TrajectoryCompilerV2().compile(record)
    compiled_fn = compile_trajectory_v2(record)
    compiled_distiller = TrajectoryDistiller().distill_v2(record)

    for compiled in (compiled_cls, compiled_fn, compiled_distiller):
        assert isinstance(compiled, CompiledSmartScriptV2)
        DagPlan.from_dict(compiled.pack)
        is_valid, reason = validate_smartscript_v2_pack(compiled.pack)
        assert is_valid, reason

    serialized = json.dumps(compiled_cls.pack)
    assert _SECRET_PASSWORD not in serialized
    assert _SECRET_API_KEY not in serialized

    params = compiled_cls.parameters
    param_types = {spec["type"] for spec in params.values()}
    assert "url" in param_types
    assert "email" in param_types
    assert "integer" in param_types
    assert "boolean" in param_types
    assert "secret" in param_types
    assert "string" in param_types

    # Repeated non-secret value ("acme-corp-shared") must be reused.
    reused = [spec for spec in params.values() if spec.get("default") == "acme-corp-shared"]
    assert len(reused) == 1
    assert reused[0]["occurrences"] >= 2

    # All secret parameters must be runtime-only with None default and {{secret_*}} placeholder.
    secret_params = [spec for spec in params.values() if spec.get("type") == "secret"]
    assert secret_params
    for spec in secret_params:
        assert spec["secret"] is True
        assert spec["runtime_only"] is True
        assert spec["default"] is None

    secret_templates = [
        node["value_template"]
        for node in compiled_cls.pack["nodes"]
        if node.get("is_secret")
    ]
    assert secret_templates
    for tpl in secret_templates:
        assert tpl.startswith("{{secret_") and tpl.endswith("}}")


def test_compile_to_file_atomic_and_rejects_traversal(tmp_path: Path) -> None:
    record = _build_rich_trajectory()
    compiler = TrajectoryCompilerV2()

    out_path = tmp_path / "compiled_pack.smartscript.v2.json"
    written = compiler.compile_to_file(record, out_path)
    assert written == out_path
    assert out_path.is_file()

    loaded = json.loads(out_path.read_text(encoding="utf-8"))
    DagPlan.from_dict(loaded)
    assert _SECRET_PASSWORD not in out_path.read_text(encoding="utf-8")

    traversal_path = tmp_path / ".." / "escape.json"
    with pytest.raises(ValueError, match=r"\.\."):
        compiler.compile_to_file(record, traversal_path)


def test_public_exports_on_ghost_hands_package() -> None:
    for symbol in (
        "TrajectoryCompilerV2",
        "CompiledSmartScriptV2",
        "compile_trajectory_v2",
        "verify_trajectory_replay_v2",
        "ReplayParityReceipt",
    ):
        assert hasattr(ghost_hands_pkg, symbol)
        assert symbol in ghost_hands_pkg.__all__


# ---------------------------------------------------------------------------
# 3. Bounded conditional loop synthesis & real in-process execution
# ---------------------------------------------------------------------------


def test_loop_synthesis_and_bounded_execution() -> None:
    record = _build_polling_trajectory()
    compiler = TrajectoryCompilerV2()

    compiled = compiler.compile(record)
    DagPlan.from_dict(compiled.pack)
    assert compiled.loop_specs

    loop_nodes = [n for n in compiled.pack["nodes"] if n.get("loop_predicate")]
    assert loop_nodes
    pred = loop_nodes[0]["loop_predicate"]
    for key in ("mode", "condition", "max_iterations", "convergence_key", "bound_source"):
        assert key in pred
    assert pred["bound_source"] == "trajectory_observed_plus_headroom"

    # G9 safety: no clock/timer keys anywhere in loop predicate.
    forbidden_clock_keys = {"wall_clock", "timeout_ms", "sleep_ms", "clock", "timer", "timestamp"}
    assert forbidden_clock_keys.isdisjoint(pred.keys())

    # Converges on iteration 2.
    attempts = {"count": 0}

    def converging_executor(step: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
        attempts["count"] += 1
        ready = attempts["count"] >= 2
        return {"ok": True, "post_state": {"ready": ready}}

    receipt = compiler.verify_replay(compiled, executor=converging_executor)
    assert receipt.parity_passed is True
    assert receipt.loop_iterations_executed == 2

    # Never converges -> fail-closed loop_bound_exceeded.
    def non_converging_executor(step: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "post_state": {"ready": False}}

    fail_receipt = compiler.verify_replay(compiled, executor=non_converging_executor)
    assert fail_receipt.status == "loop_bound_exceeded"
    assert fail_receipt.parity_passed is False

    # Explicit loop policy sets bound_source == "explicit_policy".
    explicit_compiled = compiler.compile(record, loop_policy=LoopPolicy(explicit_max_iterations=4))
    explicit_pred = next(
        n["loop_predicate"] for n in explicit_compiled.pack["nodes"] if n.get("loop_predicate")
    )
    assert explicit_pred["bound_source"] == "explicit_policy"
    assert explicit_pred["max_iterations"] == 4


# ---------------------------------------------------------------------------
# 4. Selector drift -> hosted jev-1.16.0 fallback dispatch & honest telemetry
# ---------------------------------------------------------------------------


def test_selector_drift_triggers_hosted_jev_fallback_and_recovers() -> None:
    recorder = TrajectoryRecorder(name="submit_form", source="agent_verified")
    recorder.record_step(
        phase="act",
        action="click",
        selector="#old-submit-btn",
        expected_post_state={"submitted": True},
    )
    record = recorder.build_record()
    compiled = compile_trajectory_v2(record)

    def drifting_executor(step: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
        if step.get("selector") == "#old-submit-btn":
            return {"ok": False, "drift_detected": True, "error_kind": "selector_drift"}
        if step.get("selector") == "#new-submit-btn":
            return {"ok": True, "post_state": {"submitted": True}}
        return {"ok": False, "error": f"unexpected selector {step.get('selector')}"}

    def fake_ask_pack_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "confidence": 0.95,
            "answers": {
                "heal_strategy": {"type": "choice", "choice": "reanchor", "confidence": 0.95},
                "heal_confidence": {"type": "score", "score": 4, "confidence": 0.95},
                "recovered_selector": "#new-submit-btn",
            },
            "input_tokens": 120,
            "output_tokens": 45,
            "call_id": "jev-call-001",
            "latency_ms": 18.5,
        }

    receipt = verify_trajectory_replay_v2(
        compiled,
        executor=drifting_executor,
        ask_pack_fn=fake_ask_pack_fn,
    )

    assert receipt.jev_fallback_steps == 1
    assert receipt.drift_recoveries == 1
    assert receipt.parity_passed is True
    assert receipt.jev_fallback_cost_usd > 0.0
    assert receipt.total_cost_usd == pytest.approx(
        receipt.deterministic_cost_usd + receipt.jev_fallback_cost_usd
    )

    fb = receipt.fallback_receipts[0]
    assert fb["execution_kind"] == "hosted_api"
    assert fb["provider"] == "hosted_jev_1.16.0"
    assert fb["model_id"] == HOSTED_JEV_MODEL_ID
    assert fb["fallback_triggered"] is True
    assert fb["recovered_selector"] == "#new-submit-btn"


# ---------------------------------------------------------------------------
# 5. Shadow/replay parity receipt & Tier B hard-wall pause preservation
# ---------------------------------------------------------------------------


def test_zero_cost_deterministic_replay_parity_receipt() -> None:
    recorder = TrajectoryRecorder(name="search_docs", source="agent_verified")
    recorder.record_step(
        phase="act",
        action="navigate",
        url="https://docs.example.com/search?q=smartscripts",
        expected_post_state={"url_loaded": True},
    )
    recorder.record_step(
        phase="act",
        action="type_text",
        selector="#query",
        input_name="query",
        value="smartscripts",
        expected_post_state={"query_set": True},
    )
    record = recorder.build_record()
    compiled = compile_trajectory_v2(record)

    receipt = verify_trajectory_replay_v2(compiled, trajectory=record)
    assert isinstance(receipt, ReplayParityReceipt)
    assert receipt.parity_passed is True
    assert receipt.deterministic_cost_usd == 0.0
    assert receipt.jev_fallback_steps == 0
    assert receipt.matched_steps == receipt.total_steps
    assert receipt.provenance_sha256


def test_tier_b_hard_wall_pause_preserved_until_approved() -> None:
    record = _build_tier_b_trajectory()
    compiled = compile_trajectory_v2(record)

    paused = verify_trajectory_replay_v2(compiled)
    assert paused.status == "paused_tier_b"
    assert paused.parity_passed is False
    assert paused.paused_step_id
    assert paused.hard_wall_id

    approved = verify_trajectory_replay_v2(compiled, approved_steps=[paused.paused_step_id])
    assert approved.parity_passed is True
    assert approved.status == "completed"
