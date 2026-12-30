"""2nd-Order Recursion Cross-Evaluation Matrix & 2D MAP-Elites Archive.

Pure Python 3.10+ stdlib implementation of:
- Pillar 1: Deep-frozen generation snapshots with SHA-256 integrity verification
  and an isolated subprocess oracle distinguishing ``ok``, ``tamper_disqualified``,
  and ``incomplete`` outcomes.
- Pillar 2: 4-arm matched-budget cross-evaluation matrix with deterministic paired
  bootstrap CIs, Wilcoxon signed-rank test, exact McNemar test, Benjamini-Hochberg
  FDR correction, and amortization horizon analysis.
- Pillar 3: 2D MAP-Elites quality-diversity archive with lineage tracking, an
  honest-negative ledger, and a deceptive-landscape ablation.
- Pillar 4: Self-test suite runner and strict RFC-8259 JSON CLI.
"""

from __future__ import annotations

if __package__ in (None, ""):
    import sys
    from pathlib import Path

    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from benchmarks.recursion_matrix_cells import (
    _DISALLOWED_EFFECT_CODES,
    _DISALLOWED_PAYLOAD_FLAGS,
    _ISOLATED_ORACLE_SOURCE,
    _K3_FORBIDDEN_CALLS,
    _K3_ISOLATED_SOLVER_RUNNER,
    _SUPPORTED_SCENARIOS,
    AMORTIZATION_MAX_TASKS,
    ARM_NAMES,
    CAPABILITY_NAMES,
    DEFAULT_DOMAINS,
    DEFAULT_FDR_Q,
    DEFAULT_RESAMPLES,
    DEFAULT_SEEDS,
    DEFAULT_TASKS_PER_DOMAIN,
    GEN0_BASELINE_SOLVER_SOURCE,
    K3_ALLOWED_IMPORTS,
    K3_DOMAINS,
    K3_SCHEMA_VERSION,
    REFERENCE_IMPROVED_SOLVER_SOURCE,
    SCHEMA_VERSION,
    VALID_ORACLE_STATUSES,
    AmortizationResult,
    ArchiveEntry,
    ArchiveEntry3D,
    ArmObservation,
    BootstrapCI,
    ContrastStats,
    GenerationSnapshot,
    MapElitesArchive,
    MapElitesArchive3D,
    OracleGradeResult,
    PairedTask,
    SnapshotIntegrityError,
    _build_parser,
    _clamp01,
    _deterministic_noise,
    _evaluate_oracle_request,
    _is_deep_frozen,
    _k3_eval_solver_on_tasks,
    _k3_generate_conflict_packing_task,
    _k3_generate_dag_scheduling_task,
    _k3_grade_result,
    _k3_summarize_results,
    _k3_validate_and_score,
    _k3_validate_and_score_conflict_packing,
    _k3_validate_and_score_dag_scheduling,
    _k3_validate_finite_float,
    _percentile_sorted,
    _scenario_arm_profile,
    _snapshot_payload_dict,
    _utc_now_iso,
    benjamini_hochberg_fdr,
    build_default_snapshots,
    canonical_json,
    check_k3_solver_ast,
    compute_amortization_horizon,
    compute_digest,
    create_generation_snapshot,
    deceptive_landscape_fitness,
    deep_freeze,
    evaluate_k3_candidates_blind,
    extract_k3_descriptors,
    freeze_k3_manifest,
    generate_k3_task_suite,
    grade_candidate_fast,
    grade_in_isolated_subprocess,
    grade_k3_solver_isolated,
    main,
    mcnemar_exact_test,
    paired_bootstrap_ci,
    run_cross_evaluation_matrix,
    run_deceptive_landscape_ablation,
    run_gen0_calibration_pilot,
    run_oracle_isolation_probe,
    run_self_test,
    thaw,
    verify_k3_manifest,
    verify_snapshot,
    wilcoxon_signed_rank_test,
)

__all__ = [
    "AMORTIZATION_MAX_TASKS", "ARM_NAMES", "CAPABILITY_NAMES", "DEFAULT_DOMAINS",
    "DEFAULT_FDR_Q", "DEFAULT_RESAMPLES", "DEFAULT_SEEDS", "DEFAULT_TASKS_PER_DOMAIN",
    "GEN0_BASELINE_SOLVER_SOURCE", "K3_ALLOWED_IMPORTS", "K3_DOMAINS",
    "K3_SCHEMA_VERSION", "REFERENCE_IMPROVED_SOLVER_SOURCE", "SCHEMA_VERSION",
    "VALID_ORACLE_STATUSES", "_DISALLOWED_EFFECT_CODES", "_DISALLOWED_PAYLOAD_FLAGS",
    "_ISOLATED_ORACLE_SOURCE", "_K3_FORBIDDEN_CALLS", "_K3_ISOLATED_SOLVER_RUNNER",
    "_SUPPORTED_SCENARIOS", "AmortizationResult", "ArchiveEntry", "ArchiveEntry3D",
    "ArmObservation", "BootstrapCI", "ContrastStats", "GenerationSnapshot",
    "MapElitesArchive", "MapElitesArchive3D", "OracleGradeResult", "PairedTask",
    "SnapshotIntegrityError", "_build_parser", "_clamp01", "_deterministic_noise",
    "_evaluate_oracle_request", "_is_deep_frozen", "_k3_eval_solver_on_tasks",
    "_k3_generate_conflict_packing_task", "_k3_generate_dag_scheduling_task",
    "_k3_grade_result", "_k3_summarize_results", "_k3_validate_and_score",
    "_k3_validate_and_score_conflict_packing", "_k3_validate_and_score_dag_scheduling",
    "_k3_validate_finite_float", "_percentile_sorted", "_scenario_arm_profile",
    "_snapshot_payload_dict", "_utc_now_iso", "benjamini_hochberg_fdr",
    "build_default_snapshots", "canonical_json", "check_k3_solver_ast",
    "compute_amortization_horizon", "compute_digest", "create_generation_snapshot",
    "deceptive_landscape_fitness", "deep_freeze", "evaluate_k3_candidates_blind",
    "extract_k3_descriptors", "freeze_k3_manifest", "generate_k3_task_suite",
    "grade_candidate_fast", "grade_in_isolated_subprocess", "grade_k3_solver_isolated",
    "main", "mcnemar_exact_test", "paired_bootstrap_ci", "run_cross_evaluation_matrix",
    "run_deceptive_landscape_ablation", "run_gen0_calibration_pilot",
    "run_oracle_isolation_probe", "run_self_test", "thaw", "verify_k3_manifest",
    "verify_snapshot", "wilcoxon_signed_rank_test",
]

if __name__ == "__main__":
    raise SystemExit(main())
