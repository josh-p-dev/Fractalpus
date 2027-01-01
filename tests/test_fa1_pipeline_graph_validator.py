"""Behavioral and adversarial tests for FA-1 #8882 pipeline graph validator."""

from __future__ import annotations

from datetime import datetime

import pytest

from fractalpus.smartscripts.dag_executor import validate_and_simulate_pipeline
from fractalpus.smartscripts_cells.pipeline_graph_validator import (
    ERR_CYCLE_DETECTED,
    ERR_DUPLICATE_STAGE_ID,
    ERR_EMPTY_STAGE_ID,
    ERR_INPUT_TYPE_MISMATCH,
    ERR_MISSING_REQUIRED_INPUT,
    ERR_SELF_LOOP,
    ERR_UNKNOWN_UPSTREAM_REF,
    PipelineGraphValidationError,
    PipelineStageSpec,
    simulate_pipeline_dry_run,
    validate_pipeline_graph,
)


def _diamond_stages() -> list[PipelineStageSpec]:
    return [
        PipelineStageSpec(
            stage_id="A",
            required_inputs={"seed": "str"},
            provided_outputs={"raw": "str"},
        ),
        PipelineStageSpec(
            stage_id="B",
            dependencies=("A",),
            required_inputs={"raw": "str"},
            provided_outputs={"left": "int"},
        ),
        PipelineStageSpec(
            stage_id="C",
            dependencies=("A",),
            required_inputs={"raw": "str"},
            provided_outputs={"right": "int"},
        ),
        PipelineStageSpec(
            stage_id="D",
            dependencies=("B", "C"),
            required_inputs={"left": "int", "right": "int"},
            provided_outputs={"result": "int"},
        ),
    ]


def test_valid_diamond_pipeline_report_and_dry_run() -> None:
    stages = _diamond_stages()
    report = validate_pipeline_graph(stages, initial_inputs={"seed": "str"})

    assert report.valid is True
    assert report.error_codes == ()
    assert report.diagnostics == ()
    assert report.topological_order == ("A", "B", "C", "D")
    assert report.missing_inputs == {}
    assert report.cycles == ()
    assert report.unknown_refs == {}
    assert report.duplicate_stage_ids == ()
    assert report.type_mismatches == ()
    parsed_report_ts = datetime.fromisoformat(report.timestamp)
    assert parsed_report_ts.tzinfo is not None

    sim = simulate_pipeline_dry_run(stages, initial_inputs={"seed": "str"})
    assert sim["valid"] is True
    assert sim["dry_run"] is True
    assert sim["executed_side_effects"] is False
    assert sim["topological_order"] == ("A", "B", "C", "D")
    assert sim["waves"] == (("A",), ("B", "C"), ("D",))
    assert sim["wave_count"] == 3
    assert sim["stage_count"] == 4
    assert sim["stage_bindings"] == {
        "A": {"seed": "initial"},
        "B": {"raw": "A"},
        "C": {"raw": "A"},
        "D": {"left": "B", "right": "C"},
    }
    parsed_sim_ts = datetime.fromisoformat(sim["timestamp"])
    assert parsed_sim_ts.tzinfo is not None


def test_two_node_cycle_fails_closed() -> None:
    stages = [
        PipelineStageSpec(stage_id="A", dependencies=("B",)),
        PipelineStageSpec(stage_id="B", dependencies=("A",)),
    ]
    report = validate_pipeline_graph(stages)

    assert report.valid is False
    assert ERR_CYCLE_DETECTED in report.error_codes
    assert len(report.cycles) >= 1
    assert any({"A", "B"}.issubset(set(cycle)) for cycle in report.cycles)


def test_three_node_cycle_fails_closed() -> None:
    stages = [
        PipelineStageSpec(stage_id="A", dependencies=("C",)),
        PipelineStageSpec(stage_id="B", dependencies=("A",)),
        PipelineStageSpec(stage_id="C", dependencies=("B",)),
    ]
    report = validate_pipeline_graph(stages)

    assert report.valid is False
    assert ERR_CYCLE_DETECTED in report.error_codes
    assert len(report.cycles) >= 1
    assert any({"A", "B", "C"}.issubset(set(cycle)) for cycle in report.cycles)


def test_self_loop_fails_closed() -> None:
    stages = [PipelineStageSpec(stage_id="A", dependencies=("A",))]
    report = validate_pipeline_graph(stages)

    assert report.valid is False
    assert ERR_SELF_LOOP in report.error_codes


def test_missing_required_input_binding_fails_closed() -> None:
    stages = [
        PipelineStageSpec(
            stage_id="A",
            provided_outputs={"alpha": "str"},
        ),
        PipelineStageSpec(
            stage_id="B",
            dependencies=("A",),
            required_inputs={"alpha": "str", "missing_key": "str"},
        ),
    ]
    report = validate_pipeline_graph(stages)

    assert report.valid is False
    assert ERR_MISSING_REQUIRED_INPUT in report.error_codes
    assert "B" in report.missing_inputs
    assert "missing_key" in report.missing_inputs["B"]


def test_input_output_type_mismatch_fails_closed() -> None:
    stages = [
        PipelineStageSpec(
            stage_id="A",
            provided_outputs={"data": "int"},
        ),
        PipelineStageSpec(
            stage_id="B",
            dependencies=("A",),
            required_inputs={"data": "str"},
        ),
    ]
    report = validate_pipeline_graph(stages)

    assert report.valid is False
    assert ERR_INPUT_TYPE_MISMATCH in report.error_codes
    assert len(report.type_mismatches) >= 1


def test_unknown_upstream_stage_id_fails_closed() -> None:
    stages = [
        PipelineStageSpec(stage_id="A", dependencies=("ghost",)),
    ]
    report = validate_pipeline_graph(stages)

    assert report.valid is False
    assert ERR_UNKNOWN_UPSTREAM_REF in report.error_codes
    assert "A" in report.unknown_refs
    assert "ghost" in report.unknown_refs["A"]


def test_duplicate_stage_ids_fail_closed() -> None:
    stages = [
        PipelineStageSpec(stage_id="dup"),
        PipelineStageSpec(stage_id="dup"),
    ]
    report = validate_pipeline_graph(stages)

    assert report.valid is False
    assert ERR_DUPLICATE_STAGE_ID in report.error_codes
    assert "dup" in report.duplicate_stage_ids


def test_empty_stage_id_fails_closed() -> None:
    stages = [PipelineStageSpec(stage_id="")]
    report = validate_pipeline_graph(stages)

    assert report.valid is False
    assert ERR_EMPTY_STAGE_ID in report.error_codes


def test_simulate_pipeline_dry_run_rejects_invalid_graph() -> None:
    invalid_stages = [
        PipelineStageSpec(stage_id="A", dependencies=("B",)),
        PipelineStageSpec(stage_id="B", dependencies=("A",)),
    ]
    with pytest.raises(PipelineGraphValidationError) as exc_info:
        simulate_pipeline_dry_run(invalid_stages)

    assert exc_info.value.report.valid is False
    assert ERR_CYCLE_DETECTED in exc_info.value.report.error_codes


def test_dag_executor_validate_and_simulate_pipeline_integration() -> None:
    stages = _diamond_stages()
    sim = validate_and_simulate_pipeline(stages, initial_inputs={"seed": "str"})

    assert sim["valid"] is True
    assert sim["dry_run"] is True
    assert sim["executed_side_effects"] is False
    assert sim["waves"] == (("A",), ("B", "C"), ("D",))
    assert sim["topological_order"] == ("A", "B", "C", "D")
    assert datetime.fromisoformat(sim["timestamp"]).tzinfo is not None
