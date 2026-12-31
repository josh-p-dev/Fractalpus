"""#365 Swap-Out Survival Verification Harness for portable FacultyBundles.

Replays portable ``FacultyBundle`` instances across simulated foundation-model
and orchestration-harness swaps, measuring survival retention rate, zero
harness/host leakage, and behavioral invariance under substrate swap.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.eval.legible_faculty_contract import (
    FacultyBundle,
    validate_bundle,
)

_VALID_TEXT_TRANSFORMS = frozenset({"identity", "collapse_ws", "case_upper"})


@dataclass(frozen=True)
class SubstrateProfile:
    """Abstract foundation-model + orchestration-harness substrate profile."""

    substrate_id: str
    model_family: str
    harness_id: str
    text_transform: str = "identity"

    def __post_init__(self) -> None:
        if not self.substrate_id.strip():
            raise ValueError("substrate_id must be non-empty")
        if not self.model_family.strip():
            raise ValueError("model_family must be non-empty")
        if not self.harness_id.strip():
            raise ValueError("harness_id must be non-empty")
        if self.text_transform not in _VALID_TEXT_TRANSFORMS:
            raise ValueError(
                f"Unsupported text_transform {self.text_transform!r}; expected one of {sorted(_VALID_TEXT_TRANSFORMS)}"
            )

    def normalize_record(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Apply benign substrate-specific formatting differences to a benchmark record."""
        out: dict[str, Any] = {}
        for key, val in record.items():
            if isinstance(val, str):
                if self.text_transform == "collapse_ws":
                    out[key] = " ".join(val.split())
                elif self.text_transform == "case_upper":
                    out[key] = val.upper()
                else:
                    out[key] = val
            else:
                out[key] = val
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "substrate_id": self.substrate_id,
            "model_family": self.model_family,
            "harness_id": self.harness_id,
            "text_transform": self.text_transform,
        }


DEFAULT_SWAP_SUBSTRATES: tuple[SubstrateProfile, ...] = (
    SubstrateProfile(
        substrate_id="substrate-alpha",
        model_family="foundation-family-a",
        harness_id="harness-alpha",
        text_transform="identity",
    ),
    SubstrateProfile(
        substrate_id="substrate-beta",
        model_family="foundation-family-b",
        harness_id="harness-beta",
        text_transform="collapse_ws",
    ),
    SubstrateProfile(
        substrate_id="substrate-gamma",
        model_family="foundation-family-c",
        harness_id="harness-gamma",
        text_transform="case_upper",
    ),
)


@dataclass(frozen=True)
class FacultySwapOutcome:
    """Per-contract survival outcome across all swapped substrates."""

    contract_id: str
    scale: str
    survived: bool
    behavioral_invariance_rate: float
    mismatched_episodes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "scale": self.scale,
            "survived": self.survived,
            "behavioral_invariance_rate": round(self.behavioral_invariance_rate, 6),
            "mismatched_episodes": list(self.mismatched_episodes),
        }


@dataclass(frozen=True)
class SwapSurvivalReport:
    """Structured #365 swap-out survival report with verifiable SHA-256 receipt digest."""

    bundle_id: str
    substrates: tuple[SubstrateProfile, ...]
    survival_retention_rate: float
    zero_harness_leakage: bool
    behavioral_invariance_rate: float
    contract_validity_rate: float
    all_passed: bool
    outcomes: tuple[FacultySwapOutcome, ...]
    violations: tuple[str, ...]
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "substrates": [s.to_dict() for s in self.substrates],
            "survival_retention_rate": round(self.survival_retention_rate, 6),
            "zero_harness_leakage": self.zero_harness_leakage,
            "behavioral_invariance_rate": round(self.behavioral_invariance_rate, 6),
            "contract_validity_rate": round(self.contract_validity_rate, 6),
            "all_passed": self.all_passed,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "violations": list(self.violations),
            "receipt_digest": self.receipt_digest,
        }


def _digest_payload(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def run_swap_survival_harness(
    bundle: FacultyBundle,
    benchmark_episodes: Sequence[Mapping[str, Any]],
    *,
    substrates: Sequence[SubstrateProfile] | None = None,
    invariance_tolerance: float = 1.0,
) -> SwapSurvivalReport:
    """Replay a portable FacultyBundle across foundation-model and harness swaps."""
    if isinstance(invariance_tolerance, bool) or not math.isfinite(invariance_tolerance):
        raise ValueError("invariance_tolerance must be a finite float in [0.0, 1.0]")
    if invariance_tolerance < 0.0 or invariance_tolerance > 1.0:
        raise ValueError("invariance_tolerance must be in [0.0, 1.0]")

    for ep_idx, episode in enumerate(benchmark_episodes):
        if not isinstance(episode, Mapping):
            raise TypeError(f"benchmark_episodes[{ep_idx}] must be a mapping")

    active_substrates = tuple(substrates) if substrates else DEFAULT_SWAP_SUBSTRATES
    if len(active_substrates) < 2:
        raise ValueError("Swap survival harness requires at least 2 substrates")

    sealed = bundle.with_computed_digest()
    wire_json = sealed.serialize()

    violations: list[str] = []
    reloaded_by_substrate: list[tuple[SubstrateProfile, FacultyBundle]] = []
    valid_substrates = 0
    zero_leakage = True

    for profile in active_substrates:
        reloaded = FacultyBundle.deserialize(wire_json, verify_digest=True)
        validation = validate_bundle(reloaded)
        if validation.valid:
            valid_substrates += 1
        else:
            violations.extend(f"{profile.substrate_id}:{v}" for v in validation.violations)
        if not validation.zero_harness_leakage:
            zero_leakage = False
        reloaded_by_substrate.append((profile, reloaded))

    contract_validity_rate = valid_substrates / len(active_substrates)
    base_profile, base_bundle = reloaded_by_substrate[0]

    outcomes: list[FacultySwapOutcome] = []
    total_checks = 0
    total_matches = 0

    for contract_idx, base_contract in enumerate(base_bundle.contracts):
        mismatched: list[str] = []
        contract_checks = 0
        contract_matches = 0

        for ep_idx, episode in enumerate(benchmark_episodes):
            ep_id = str(episode.get("episode_id", f"ep-{ep_idx}"))
            base_action = base_contract.evaluate_record(base_profile.normalize_record(episode))
            for swap_profile, swap_bundle in reloaded_by_substrate[1:]:
                swap_contract = swap_bundle.contracts[contract_idx]
                swap_action = swap_contract.evaluate_record(swap_profile.normalize_record(episode))
                contract_checks += 1
                total_checks += 1
                if swap_action == base_action:
                    contract_matches += 1
                    total_matches += 1
                else:
                    mismatched.append(f"{ep_id}@{swap_profile.substrate_id}")

        invariance = (contract_matches / contract_checks) if contract_checks > 0 else 1.0
        survived = (invariance >= invariance_tolerance) and (contract_validity_rate == 1.0) and zero_leakage
        outcomes.append(
            FacultySwapOutcome(
                contract_id=base_contract.contract_id,
                scale=base_contract.scale,
                survived=survived,
                behavioral_invariance_rate=invariance,
                mismatched_episodes=tuple(mismatched),
            )
        )

    survival_retention_rate = (
        sum(1 for o in outcomes if o.survived) / len(outcomes) if outcomes else 0.0
    )
    behavioral_invariance_rate = (total_matches / total_checks) if total_checks > 0 else 1.0
    all_passed = (
        len(outcomes) > 0
        and len(violations) == 0
        and zero_leakage
        and contract_validity_rate == 1.0
        and math.isfinite(survival_retention_rate)
        and math.isfinite(behavioral_invariance_rate)
        and survival_retention_rate >= invariance_tolerance
        and behavioral_invariance_rate >= invariance_tolerance
    )

    core = {
        "bundle_id": sealed.bundle_id,
        "substrates": [s.to_dict() for s in active_substrates],
        "survival_retention_rate": round(survival_retention_rate, 6),
        "zero_harness_leakage": zero_leakage,
        "behavioral_invariance_rate": round(behavioral_invariance_rate, 6),
        "contract_validity_rate": round(contract_validity_rate, 6),
        "all_passed": all_passed,
        "outcomes": [o.to_dict() for o in outcomes],
        "violations": violations,
    }
    return SwapSurvivalReport(
        bundle_id=sealed.bundle_id,
        substrates=active_substrates,
        survival_retention_rate=survival_retention_rate,
        zero_harness_leakage=zero_leakage,
        behavioral_invariance_rate=behavioral_invariance_rate,
        contract_validity_rate=contract_validity_rate,
        all_passed=all_passed,
        outcomes=tuple(outcomes),
        violations=tuple(violations),
        receipt_digest=_digest_payload(core),
    )
