"""Epistemic calibration tracking and dual-blade review scoring package."""

from __future__ import annotations

from fractalpus.calibration.brier_tracker import (
    DEFAULT_OUTCOMES_PATH,
    VALID_VERDICTS,
    CalibrationOutcome,
    EpistemicUncertaintyAssessment,
    PersonaCalibrationReport,
    TemperatureCalibrator,
    aggregate_colmad_verdict,
    append_outcome,
    assess_epistemic_uncertainty,
    compute_colmad_weights,
    evaluate_persona,
    load_outcomes,
    record_causal_blame_outcome,
    sync_causal_blame_to_brier,
)
from fractalpus.calibration.dual_blade_scorer import (
    BladeOneResult,
    BladeTwoResult,
    DualBladeReport,
    DualBladeVerdict,
    JevRubricResult,
    evaluate_blade_one_sandbagging,
    evaluate_blade_two_review,
    evaluate_dual_blade,
)

__all__ = [
    "BladeOneResult",
    "BladeTwoResult",
    "CalibrationOutcome",
    "DEFAULT_OUTCOMES_PATH",
    "DualBladeReport",
    "DualBladeVerdict",
    "EpistemicUncertaintyAssessment",
    "JevRubricResult",
    "PersonaCalibrationReport",
    "TemperatureCalibrator",
    "VALID_VERDICTS",
    "aggregate_colmad_verdict",
    "append_outcome",
    "assess_epistemic_uncertainty",
    "compute_colmad_weights",
    "evaluate_blade_one_sandbagging",
    "evaluate_blade_two_review",
    "evaluate_dual_blade",
    "evaluate_persona",
    "load_outcomes",
    "record_causal_blame_outcome",
    "sync_causal_blame_to_brier",
]
