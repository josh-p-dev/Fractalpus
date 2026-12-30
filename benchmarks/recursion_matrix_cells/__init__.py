"""Explicit re-export package for the decomposed recursion matrix benchmark."""

from __future__ import annotations

from .cli import _build_parser as _build_parser
from .cli import main as main
from .core import _DISALLOWED_EFFECT_CODES as _DISALLOWED_EFFECT_CODES
from .core import _DISALLOWED_PAYLOAD_FLAGS as _DISALLOWED_PAYLOAD_FLAGS
from .core import AMORTIZATION_MAX_TASKS as AMORTIZATION_MAX_TASKS
from .core import ARM_NAMES as ARM_NAMES
from .core import CAPABILITY_NAMES as CAPABILITY_NAMES
from .core import DEFAULT_DOMAINS as DEFAULT_DOMAINS
from .core import DEFAULT_FDR_Q as DEFAULT_FDR_Q
from .core import DEFAULT_RESAMPLES as DEFAULT_RESAMPLES
from .core import DEFAULT_SEEDS as DEFAULT_SEEDS
from .core import DEFAULT_TASKS_PER_DOMAIN as DEFAULT_TASKS_PER_DOMAIN
from .core import SCHEMA_VERSION as SCHEMA_VERSION
from .core import VALID_ORACLE_STATUSES as VALID_ORACLE_STATUSES
from .core import SnapshotIntegrityError as SnapshotIntegrityError
from .core import _is_deep_frozen as _is_deep_frozen
from .core import _utc_now_iso as _utc_now_iso
from .core import canonical_json as canonical_json
from .core import compute_digest as compute_digest
from .core import deep_freeze as deep_freeze
from .core import thaw as thaw
from .k3_archive import ArchiveEntry3D as ArchiveEntry3D
from .k3_archive import MapElitesArchive3D as MapElitesArchive3D
from .k3_archive import extract_k3_descriptors as extract_k3_descriptors
from .k3_eval import _k3_eval_solver_on_tasks as _k3_eval_solver_on_tasks
from .k3_eval import _k3_summarize_results as _k3_summarize_results
from .k3_eval import evaluate_k3_candidates_blind as evaluate_k3_candidates_blind
from .k3_eval import freeze_k3_manifest as freeze_k3_manifest
from .k3_eval import run_gen0_calibration_pilot as run_gen0_calibration_pilot
from .k3_eval import verify_k3_manifest as verify_k3_manifest
from .k3_isolation import _K3_ISOLATED_SOLVER_RUNNER as _K3_ISOLATED_SOLVER_RUNNER
from .k3_isolation import _k3_grade_result as _k3_grade_result
from .k3_isolation import check_k3_solver_ast as check_k3_solver_ast
from .k3_isolation import grade_k3_solver_isolated as grade_k3_solver_isolated
from .k3_solvers import GEN0_BASELINE_SOLVER_SOURCE as GEN0_BASELINE_SOLVER_SOURCE
from .k3_solvers import (
    REFERENCE_IMPROVED_SOLVER_SOURCE as REFERENCE_IMPROVED_SOLVER_SOURCE,
)
from .k3_tasks import _K3_FORBIDDEN_CALLS as _K3_FORBIDDEN_CALLS
from .k3_tasks import K3_ALLOWED_IMPORTS as K3_ALLOWED_IMPORTS
from .k3_tasks import K3_DOMAINS as K3_DOMAINS
from .k3_tasks import K3_SCHEMA_VERSION as K3_SCHEMA_VERSION
from .k3_tasks import (
    _k3_generate_conflict_packing_task as _k3_generate_conflict_packing_task,
)
from .k3_tasks import (
    _k3_generate_dag_scheduling_task as _k3_generate_dag_scheduling_task,
)
from .k3_tasks import _k3_validate_and_score as _k3_validate_and_score
from .k3_tasks import (
    _k3_validate_and_score_conflict_packing as _k3_validate_and_score_conflict_packing,
)
from .k3_tasks import (
    _k3_validate_and_score_dag_scheduling as _k3_validate_and_score_dag_scheduling,
)
from .k3_tasks import _k3_validate_finite_float as _k3_validate_finite_float
from .k3_tasks import generate_k3_task_suite as generate_k3_task_suite
from .map_elites import ArchiveEntry as ArchiveEntry
from .map_elites import MapElitesArchive as MapElitesArchive
from .map_elites import deceptive_landscape_fitness as deceptive_landscape_fitness
from .map_elites import (
    run_deceptive_landscape_ablation as run_deceptive_landscape_ablation,
)
from .matrix import _SUPPORTED_SCENARIOS as _SUPPORTED_SCENARIOS
from .matrix import _clamp01 as _clamp01
from .matrix import _deterministic_noise as _deterministic_noise
from .matrix import _scenario_arm_profile as _scenario_arm_profile
from .matrix import run_cross_evaluation_matrix as run_cross_evaluation_matrix
from .oracle import _ISOLATED_ORACLE_SOURCE as _ISOLATED_ORACLE_SOURCE
from .oracle import OracleGradeResult as OracleGradeResult
from .oracle import _evaluate_oracle_request as _evaluate_oracle_request
from .oracle import grade_candidate_fast as grade_candidate_fast
from .oracle import grade_in_isolated_subprocess as grade_in_isolated_subprocess
from .oracle import run_oracle_isolation_probe as run_oracle_isolation_probe
from .self_test import (
    run_self_test as run_self_test,
)
from .snapshots import GenerationSnapshot as GenerationSnapshot
from .snapshots import _snapshot_payload_dict as _snapshot_payload_dict
from .snapshots import build_default_snapshots as build_default_snapshots
from .snapshots import create_generation_snapshot as create_generation_snapshot
from .snapshots import verify_snapshot as verify_snapshot
from .stats import AmortizationResult as AmortizationResult
from .stats import ArmObservation as ArmObservation
from .stats import BootstrapCI as BootstrapCI
from .stats import ContrastStats as ContrastStats
from .stats import PairedTask as PairedTask
from .stats import _percentile_sorted as _percentile_sorted
from .stats import benjamini_hochberg_fdr as benjamini_hochberg_fdr
from .stats import compute_amortization_horizon as compute_amortization_horizon
from .stats import mcnemar_exact_test as mcnemar_exact_test
from .stats import paired_bootstrap_ci as paired_bootstrap_ci
from .stats import wilcoxon_signed_rank_test as wilcoxon_signed_rank_test

__all__ = [
    "AMORTIZATION_MAX_TASKS",
    "ARM_NAMES",
    "CAPABILITY_NAMES",
    "DEFAULT_DOMAINS",
    "DEFAULT_FDR_Q",
    "DEFAULT_RESAMPLES",
    "DEFAULT_SEEDS",
    "DEFAULT_TASKS_PER_DOMAIN",
    "GEN0_BASELINE_SOLVER_SOURCE",
    "K3_ALLOWED_IMPORTS",
    "K3_DOMAINS",
    "K3_SCHEMA_VERSION",
    "REFERENCE_IMPROVED_SOLVER_SOURCE",
    "SCHEMA_VERSION",
    "VALID_ORACLE_STATUSES",
    "_DISALLOWED_EFFECT_CODES",
    "_DISALLOWED_PAYLOAD_FLAGS",
    "_ISOLATED_ORACLE_SOURCE",
    "_K3_FORBIDDEN_CALLS",
    "_K3_ISOLATED_SOLVER_RUNNER",
    "_SUPPORTED_SCENARIOS",
    "AmortizationResult",
    "ArchiveEntry",
    "ArchiveEntry3D",
    "ArmObservation",
    "BootstrapCI",
    "ContrastStats",
    "GenerationSnapshot",
    "MapElitesArchive",
    "MapElitesArchive3D",
    "OracleGradeResult",
    "PairedTask",
    "SnapshotIntegrityError",
    "_build_parser",
    "_clamp01",
    "_deterministic_noise",
    "_evaluate_oracle_request",
    "_is_deep_frozen",
    "_k3_eval_solver_on_tasks",
    "_k3_generate_conflict_packing_task",
    "_k3_generate_dag_scheduling_task",
    "_k3_grade_result",
    "_k3_summarize_results",
    "_k3_validate_and_score",
    "_k3_validate_and_score_conflict_packing",
    "_k3_validate_and_score_dag_scheduling",
    "_k3_validate_finite_float",
    "_percentile_sorted",
    "_scenario_arm_profile",
    "_snapshot_payload_dict",
    "_utc_now_iso",
    "benjamini_hochberg_fdr",
    "build_default_snapshots",
    "canonical_json",
    "check_k3_solver_ast",
    "compute_amortization_horizon",
    "compute_digest",
    "create_generation_snapshot",
    "deceptive_landscape_fitness",
    "deep_freeze",
    "evaluate_k3_candidates_blind",
    "extract_k3_descriptors",
    "freeze_k3_manifest",
    "generate_k3_task_suite",
    "grade_candidate_fast",
    "grade_in_isolated_subprocess",
    "grade_k3_solver_isolated",
    "main",
    "mcnemar_exact_test",
    "paired_bootstrap_ci",
    "run_cross_evaluation_matrix",
    "run_deceptive_landscape_ablation",
    "run_gen0_calibration_pilot",
    "run_oracle_isolation_probe",
    "run_self_test",
    "thaw",
    "verify_k3_manifest",
    "verify_snapshot",
    "wilcoxon_signed_rank_test",
]
