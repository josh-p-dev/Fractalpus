"""Active-Inference Value-of-Information (VoI) Scout Allocator package."""

from __future__ import annotations

from .allocator import (
    AllocationDecision,
    ObservationResult,
    ScoutTarget,
    TargetValuation,
    VoIScoutAllocator,
    expected_information_gain,
    expected_value_of_sample_information,
    scan_repo_targets,
    shannon_entropy,
)

__all__ = [
    "AllocationDecision",
    "ObservationResult",
    "ScoutTarget",
    "TargetValuation",
    "VoIScoutAllocator",
    "expected_information_gain",
    "expected_value_of_sample_information",
    "scan_repo_targets",
    "shannon_entropy",
]
