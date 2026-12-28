"""Active-Inference Value-of-Information (VoI) Scout Allocator package."""

from __future__ import annotations

from .active_experiment_designer import (
    ActiveExperimentDesigner,
    ConformalRiskOracleProtocol,
    DEFAULT_PROBE_MENU,
    ExperimentStepReceipt,
    ProbeValuation,
    SequentialExperimentPlanReceipt,
    VerificationProbe,
)
from .allocator import (
    AllocationDecision,
    ObservationResult,
    ScoutTarget,
    StoppingReceipt,
    TargetValuation,
    VoILoopResult,
    VoIScoutAllocator,
    expected_information_gain,
    expected_value_of_sample_information,
    scan_repo_targets,
    shannon_entropy,
)
from .benchmark import (
    VoIBenchmarkReport,
    VoIBenchmarkTaskResult,
    run_voi_compute_benchmark,
)
from .manifest_compiler import compile_voi_scout_manifest, run_stage1_voi_scouting
from .token_accounting import count_tokens_exact

__all__ = [
    "ActiveExperimentDesigner",
    "AllocationDecision",
    "ConformalRiskOracleProtocol",
    "DEFAULT_PROBE_MENU",
    "ExperimentStepReceipt",
    "ObservationResult",
    "ProbeValuation",
    "ScoutTarget",
    "SequentialExperimentPlanReceipt",
    "StoppingReceipt",
    "TargetValuation",
    "VerificationProbe",
    "VoIBenchmarkReport",
    "VoIBenchmarkTaskResult",
    "VoILoopResult",
    "VoIScoutAllocator",
    "compile_voi_scout_manifest",
    "count_tokens_exact",
    "expected_information_gain",
    "expected_value_of_sample_information",
    "run_stage1_voi_scouting",
    "run_voi_compute_benchmark",
    "scan_repo_targets",
    "shannon_entropy",
]
