"""Self-optimizing rubric evaluation, diagnosis, rewrite, and promotion gate.

Thin backward-compatibility facade re-exporting 100% of public and internal
symbols from cohesive pure-stdlib sibling cells:

- ``_rubric_optimizer_models``: constants, rewrite patterns, and dataclasses
- ``_rubric_optimizer_scoring``: validation, calibration metrics, e-values, evaluation
- ``_rubric_optimizer_engine``: JSONL loading, diagnosis, rewrites, Pareto archive, gating

Pure Python 3.10+ stdlib implementation with zero network calls during
default/offline execution. Reuses ``craft_advisor.lint_jev_pack`` and
``craft_advisor.JEV_1_16_MODEL`` as the single source of truth.
"""

from __future__ import annotations

from ._rubric_optimizer_engine import (
    ParetoArchive as ParetoArchive,
    _apply_rewrites as _apply_rewrites,
    _dominates as _dominates,
    _index_unique_heldout as _index_unique_heldout,
    _normalize_criteria_text as _normalize_criteria_text,
    _observation_brier as _observation_brier,
    _outcomes_match as _outcomes_match,
    _split_compound_instruction as _split_compound_instruction,
    diagnose_rubric as diagnose_rubric,
    evaluate_promotion_gate as evaluate_promotion_gate,
    optimize_rubric as optimize_rubric,
    propose_non_jagged_variants as propose_non_jagged_variants,
)
from ._rubric_optimizer_models import (
    DEFAULT_E_VALUE_BETTING_LAMBDAS as DEFAULT_E_VALUE_BETTING_LAMBDAS,
    DEFAULT_JEV_MODEL as DEFAULT_JEV_MODEL,
    PRODUCER_ID as PRODUCER_ID,
    JaggednessDiagnosis as JaggednessDiagnosis,
    ParetoEntry as ParetoEntry,
    RubricMetrics as RubricMetrics,
    RubricObservation as RubricObservation,
    RubricPromotionVerdict as RubricPromotionVerdict,
    RubricSpec as RubricSpec,
    _COMPOUND_SPLIT_RE as _COMPOUND_SPLIT_RE,
    _FILLER_REWRITES as _FILLER_REWRITES,
    _INVERTED_TRUE_PREFIX_RE as _INVERTED_TRUE_PREFIX_RE,
    _NEGATION_REWRITES as _NEGATION_REWRITES,
    _VAGUE_REWRITES as _VAGUE_REWRITES,
)
from ._rubric_optimizer_scoring import (
    _average_ranks as _average_ranks,
    _coerce_choice_probs as _coerce_choice_probs,
    _collect_choice_classes as _collect_choice_classes,
    _compute_calibration_bins as _compute_calibration_bins,
    _load_outcomes_index as _load_outcomes_index,
    _median as _median,
    _normalize_scalar as _normalize_scalar,
    _require_finite_float as _require_finite_float,
    _validate_choice_prob_dict as _validate_choice_prob_dict,
    _validate_unit_prob as _validate_unit_prob,
    brier_score_binary as brier_score_binary,
    brier_score_multiclass as brier_score_multiclass,
    compute_e_value_brier_diff as compute_e_value_brier_diff,
    compute_f1_accuracy as compute_f1_accuracy,
    compute_log_e_value_brier_diff as compute_log_e_value_brier_diff,
    evaluate_rubric as evaluate_rubric,
    expected_calibration_error as expected_calibration_error,
    load_observations_jsonl as load_observations_jsonl,
    log_loss_binary as log_loss_binary,
    log_loss_multiclass as log_loss_multiclass,
    pearson_correlation as pearson_correlation,
    spearman_correlation as spearman_correlation,
)

__all__ = [
    "DEFAULT_E_VALUE_BETTING_LAMBDAS",
    "DEFAULT_JEV_MODEL",
    "JaggednessDiagnosis",
    "PRODUCER_ID",
    "ParetoArchive",
    "ParetoEntry",
    "RubricMetrics",
    "RubricObservation",
    "RubricPromotionVerdict",
    "RubricSpec",
    "brier_score_binary",
    "brier_score_multiclass",
    "compute_e_value_brier_diff",
    "compute_f1_accuracy",
    "compute_log_e_value_brier_diff",
    "diagnose_rubric",
    "evaluate_promotion_gate",
    "evaluate_rubric",
    "expected_calibration_error",
    "load_observations_jsonl",
    "log_loss_binary",
    "log_loss_multiclass",
    "optimize_rubric",
    "pearson_correlation",
    "propose_non_jagged_variants",
    "spearman_correlation",
]
