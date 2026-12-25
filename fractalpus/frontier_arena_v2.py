"""Frontier Arena v2: Anti-Ceiling, ZPD-Replenished, IRT + Pareto Evaluation Engine.

Pure Python stdlib implementation integrating:
- `PivotController` (`fractalpus.pivot_controller`) for monotonic pivot signaling on saturation.
- `QuorumBallot` / `Vote` (`fractalpus.quorum_policy`) for diverse-model verifier quorum on suite replenishment.
- `ZPDProposer` / `AdversarialTestVerifier` (`benchmarks.rsi.autocurriculum`) for ZPD task generation and witness verification.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Sequence

from benchmarks.rsi.autocurriculum import AZRTask, AdversarialTestVerifier, ZPDProposer
from fractalpus.eval_firewall import SymmetricEProcess
from fractalpus.pivot_controller import (
    PivotController,
    PivotEvent,
    PivotEventKind,
    PivotSeverity,
    PivotState,
)
from fractalpus.quorum_policy import (
    BallotOutcome,
    QuorumBallot,
    Vote,
    _canonical_model_family,
)

__all__ = [
    "DEFAULT_MIN_DISCRIMINATION",
    "DEFAULT_POINT_SATURATION",
    "DEFAULT_SATURATION_THRESHOLD",
    "DEFAULT_ZPD_BAND",
    "ArenaTask",
    "FrontierArenaV2",
    "FrontierLeaderboard",
    "IRTCalibrationSummary",
    "ParetoEntry",
    "RetirementReceipt",
    "SuiteState",
    "SuiteStatus",
    "TrialOutcome",
    "check_budget_parity",
    "wilson_lower_bound",
]

DEFAULT_ZPD_BAND: tuple[float, float] = (0.35, 0.75)
DEFAULT_SATURATION_THRESHOLD: float = 0.90
DEFAULT_POINT_SATURATION: float = 0.95
DEFAULT_MIN_DISCRIMINATION: float = 0.25

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_FORBIDDEN_PROMPT_KEYS = frozenset({"witness_solution", "contamination_canary"})
_INERT_AST_KEY_PREFIXES = ("_noop", "_pad", "_comment", "_meta")


class SuiteStatus(str, Enum):
    """Lifecycle status of an evaluation suite."""

    ACTIVE = "ACTIVE"
    SATURATED = "SATURATED"
    GRAVEYARDED = "GRAVEYARDED"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_sha256(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sanitize_prompt_obj(obj: Any) -> Any:
    """Recursively deep-copy JSON-like objects and strip forbidden keys."""
    if isinstance(obj, dict):
        return {
            copy.deepcopy(k): _sanitize_prompt_obj(v)
            for k, v in obj.items()
            if not (isinstance(k, str) and k.lower() in _FORBIDDEN_PROMPT_KEYS)
        }
    if isinstance(obj, list):
        return [_sanitize_prompt_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_sanitize_prompt_obj(item) for item in obj)
    return copy.deepcopy(obj)


def _strip_inert_ast_keys(obj: Any) -> Any:
    """Recursively strip inert padding keys before canonical AST hashing."""
    if isinstance(obj, dict):
        return {
            k: _strip_inert_ast_keys(v)
            for k, v in obj.items()
            if not (isinstance(k, str) and k.lower().startswith(_INERT_AST_KEY_PREFIXES))
        }
    if isinstance(obj, list):
        return [_strip_inert_ast_keys(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_strip_inert_ast_keys(item) for item in obj)
    return obj


def _validate_min_trials(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"min_trials must be a strict int >= 1, got {value!r}")
    return value


def _normalize_model_family(model_family: str) -> str:
    """Normalize model family name to its canonical prefix (e.g. 'google/gemini-2.5-pro' -> 'gemini')."""
    normalized = (model_family or "").strip().lower()
    if "/" in normalized:
        normalized = normalized.rsplit("/", 1)[-1].strip()
    return _canonical_model_family(normalized)


def check_budget_parity(
    specialist_tokens: int, generalist_tokens: int, max_ratio: float = 0.05
) -> tuple[bool, float]:
    """Check whether specialist and generalist token budgets are within max_ratio parity."""
    if (
        isinstance(specialist_tokens, bool)
        or not isinstance(specialist_tokens, int)
        or specialist_tokens < 0
    ):
        raise ValueError(f"specialist_tokens must be a non-negative int, got {specialist_tokens!r}")
    if (
        isinstance(generalist_tokens, bool)
        or not isinstance(generalist_tokens, int)
        or generalist_tokens < 0
    ):
        raise ValueError(f"generalist_tokens must be a non-negative int, got {generalist_tokens!r}")
    if not math.isfinite(max_ratio) or max_ratio < 0.0:
        raise ValueError(f"max_ratio must be finite and >= 0.0, got {max_ratio!r}")
    denom = max(specialist_tokens, generalist_tokens)
    if denom == 0:
        return (True, 0.0)
    ratio = abs(specialist_tokens - generalist_tokens) / denom
    return (ratio <= max_ratio, ratio)


def wilson_lower_bound(wins: int, total: int, z: float = 1.96) -> float:
    """Compute the Wilson score lower bound for a binomial proportion."""
    if total <= 0:
        return 0.0
    if wins < 0 or wins > total:
        raise ValueError(f"wins ({wins}) must be in [0, total ({total})]")
    p = wins / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = p + z2 / (2.0 * total)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)
    return max(0.0, (center - margin) / denom)


@dataclass(frozen=True)
class ArenaTask:
    """Frozen, JSON-serializable evaluation task with contamination canary."""

    task_id: str
    suite_id: str
    domain: str
    difficulty: float
    canary_hash: str
    prompt_or_ast: Any
    witness_solution: Any
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            isinstance(self.difficulty, bool)
            or not isinstance(self.difficulty, (int, float))
            or not math.isfinite(self.difficulty)
        ):
            raise ValueError(
                f"difficulty must be a finite numeric value, got {self.difficulty!r}"
            )

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "suite_id": self.suite_id,
            "domain": self.domain,
            "difficulty": self.difficulty,
            "canary_hash": self.canary_hash,
            "prompt_or_ast": _sanitize_prompt_obj(self.prompt_or_ast),
            "metadata": _sanitize_prompt_obj(self.metadata),
        }

    def to_dict(self, *, include_witness: bool = False) -> dict[str, Any]:
        if not include_witness:
            return self.to_prompt_dict()
        return {
            "task_id": self.task_id,
            "suite_id": self.suite_id,
            "domain": self.domain,
            "difficulty": self.difficulty,
            "canary_hash": self.canary_hash,
            "prompt_or_ast": copy.deepcopy(self.prompt_or_ast),
            "witness_solution": copy.deepcopy(self.witness_solution),
            "metadata": copy.deepcopy(self.metadata),
        }


@dataclass(frozen=True)
class TrialOutcome:
    """Frozen, JSON-serializable outcome of a single arm-task trial."""

    arm_id: str
    suite_id: str
    task_id: str
    passed: bool
    cost_usd: float
    latency_ms: float
    model_family: str = ""
    timestamp_utc: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    compute_cost: float = 0.0
    critical_checks_ok: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.arm_id, str) or not self.arm_id.strip():
            raise ValueError(f"arm_id must be a non-empty string, got {self.arm_id!r}")
        if not isinstance(self.passed, bool):
            raise ValueError(f"passed must be a strict bool, got {self.passed!r}")
        if not isinstance(self.critical_checks_ok, bool):
            raise ValueError(
                f"critical_checks_ok must be a strict bool, got {self.critical_checks_ok!r}"
            )
        for name in ("cost_usd", "latency_ms", "compute_cost"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{name} must be finite and >= 0.0, got {val!r}")
        for name in ("input_tokens", "output_tokens", "total_tokens"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"{name} must be a non-negative int, got {val!r}")
        if self.total_tokens == 0 and (self.input_tokens > 0 or self.output_tokens > 0):
            object.__setattr__(self, "total_tokens", self.input_tokens + self.output_tokens)
        elif self.total_tokens > 0 and self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError(
                f"total_tokens ({self.total_tokens}) must equal input_tokens + output_tokens "
                f"({self.input_tokens + self.output_tokens})"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "suite_id": self.suite_id,
            "task_id": self.task_id,
            "passed": self.passed,
            "cost_usd": self.cost_usd,
            "latency_ms": self.latency_ms,
            "model_family": self.model_family,
            "timestamp_utc": self.timestamp_utc,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "compute_cost": self.compute_cost,
            "critical_checks_ok": self.critical_checks_ok,
        }


@dataclass(frozen=True)
class RetirementReceipt:
    """Immutable receipt emitted when a saturated suite is graveyarded."""

    suite_id: str
    domain: str
    reason: str
    top_arms: tuple[str, ...]
    wilson_lower_bounds: dict[str, float]
    discrimination: float
    total_trials: int
    retired_utc: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "domain": self.domain,
            "reason": self.reason,
            "top_arms": list(self.top_arms),
            "wilson_lower_bounds": dict(self.wilson_lower_bounds),
            "discrimination": self.discrimination,
            "total_trials": self.total_trials,
            "retired_utc": self.retired_utc,
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class SuiteState:
    """Frozen state snapshot of an evaluation suite."""

    suite_id: str
    domain: str
    status: SuiteStatus
    generation: int
    tasks: tuple[ArenaTask, ...]
    canary_hashes: frozenset[str]
    retirement_receipt: dict[str, Any] | None = None

    def to_dict(self, *, include_witness: bool = False) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "domain": self.domain,
            "status": self.status.value,
            "generation": self.generation,
            "tasks": [t.to_dict(include_witness=include_witness) for t in self.tasks],
            "canary_hashes": sorted(self.canary_hashes),
            "retirement_receipt": dict(self.retirement_receipt)
            if self.retirement_receipt is not None
            else None,
        }


@dataclass(frozen=True)
class IRTCalibrationSummary:
    """2PL-inspired Item Response Theory calibration summary."""

    arm_abilities: dict[str, float]
    suite_difficulties: dict[str, float]
    suite_discriminations: dict[str, float]
    converged: bool
    iterations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_abilities": dict(self.arm_abilities),
            "suite_difficulties": dict(self.suite_difficulties),
            "suite_discriminations": dict(self.suite_discriminations),
            "converged": self.converged,
            "iterations": self.iterations,
        }


@dataclass(frozen=True)
class ParetoEntry:
    """Single arm entry on the Frontier Pareto leaderboard."""

    arm_id: str
    elo_rating: float
    quality_score: float
    mean_cost_usd: float
    mean_latency_ms: float
    is_pareto_optimal: bool
    trials_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "elo_rating": self.elo_rating,
            "quality_score": self.quality_score,
            "mean_cost_usd": self.mean_cost_usd,
            "mean_latency_ms": self.mean_latency_ms,
            "is_pareto_optimal": self.is_pareto_optimal,
            "trials_count": self.trials_count,
        }


@dataclass(frozen=True)
class FrontierLeaderboard:
    """Headline Frontier Arena leaderboard computed strictly over ACTIVE suites."""

    active_suites_count: int
    retired_saturated_count: int
    honesty_tag: str
    entries: tuple[ParetoEntry, ...]
    irt_summary: IRTCalibrationSummary
    generated_utc: str
    provenance_sha256: str
    run_receipt: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.honesty_tag not in {"unit_verified", "live_verified"}:
            raise ValueError(
                f"honesty_tag must be 'unit_verified' or 'live_verified', got {self.honesty_tag!r}"
            )
        if self.honesty_tag == "live_verified":
            receipt = self.run_receipt
            receipt_sha = receipt.get("receipt_sha256") if isinstance(receipt, Mapping) else None
            provenance = receipt.get("provenance") if isinstance(receipt, Mapping) else None
            if (
                not isinstance(receipt, Mapping)
                or not isinstance(receipt_sha, str)
                or not _SHA256_HEX_RE.fullmatch(receipt_sha)
                or not isinstance(provenance, str)
                or not provenance.strip()
            ):
                raise ValueError(
                    "honesty_tag='live_verified' requires immutable run_receipt with "
                    "valid 64-hex receipt_sha256 and non-empty provenance"
                )
        if isinstance(self.run_receipt, Mapping):
            object.__setattr__(self, "run_receipt", copy.deepcopy(dict(self.run_receipt)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_suites_count": self.active_suites_count,
            "retired_saturated_count": self.retired_saturated_count,
            "honesty_tag": self.honesty_tag,
            "entries": [e.to_dict() for e in self.entries],
            "irt_summary": self.irt_summary.to_dict(),
            "generated_utc": self.generated_utc,
            "provenance_sha256": self.provenance_sha256,
            "run_receipt": copy.deepcopy(self.run_receipt) if self.run_receipt is not None else None,
        }

    def to_markdown(self) -> str:
        lines = [
            f"# Frontier Arena v2 Leaderboard ({self.honesty_tag})",
            "",
            f"- Active Suites: {self.active_suites_count}",
            f"- Retired/Saturated Suites: {self.retired_saturated_count}",
            f"- Generated UTC: {self.generated_utc}",
            f"- Provenance SHA-256: `{self.provenance_sha256[:16]}...`",
            "",
            "| Arm | Elo | Quality | Mean Cost ($) | Mean Latency (ms) | Pareto | Trials |",
            "|---|---:|---:|---:|---:|:---:|---:|",
        ]
        for e in self.entries:
            pareto_mark = "YES" if e.is_pareto_optimal else "no"
            lines.append(
                f"| {e.arm_id} | {e.elo_rating:.1f} | {e.quality_score:.3f} | "
                f"{e.mean_cost_usd:.4f} | {e.mean_latency_ms:.1f} | {pareto_mark} | {e.trials_count} |"
            )
        return "\n".join(lines)


class FrontierArenaV2:
    """Anti-ceiling, ZPD-replenished, IRT + Pareto Frontier Arena engine."""

    def __init__(
        self,
        *,
        seed: int = 20261220,
        saturation_threshold: float = DEFAULT_SATURATION_THRESHOLD,
        point_saturation: float = DEFAULT_POINT_SATURATION,
        min_trials: int = 10,
        min_discrimination: float = DEFAULT_MIN_DISCRIMINATION,
        zpd_band: tuple[float, float] = DEFAULT_ZPD_BAND,
        pivot_controller: PivotController | None = None,
    ) -> None:
        self.seed = seed
        self.saturation_threshold = saturation_threshold
        self.point_saturation = point_saturation
        self.min_trials = _validate_min_trials(min_trials)
        self.min_discrimination = min_discrimination
        self.zpd_band = zpd_band
        self.pivot_controller = pivot_controller

        self._suites: dict[str, SuiteState] = {}
        self._known_canaries: set[str] = set()
        self._known_program_hashes: set[str] = set()
        self._outcomes: list[TrialOutcome] = []
        self._receipts: dict[str, RetirementReceipt] = {}
        self._proposer = ZPDProposer(
            seed=seed, zpd_low=zpd_band[0], zpd_high=zpd_band[1]
        )
        self._verifier = AdversarialTestVerifier(seed=seed)

    @staticmethod
    def wilson_lower_bound(wins: int, total: int, z: float = 1.96) -> float:
        return wilson_lower_bound(wins, total, z=z)

    def register_suite(
        self,
        suite_id: str,
        domain: str,
        tasks: Sequence[ArenaTask],
        generation: int = 0,
    ) -> SuiteState:
        """Register a new ACTIVE suite, rejecting duplicate canary hashes."""
        if suite_id in self._suites:
            raise ValueError(f"Suite {suite_id!r} already registered")
        if not tasks:
            raise ValueError("Suite must contain at least one ArenaTask")

        local_canaries: set[str] = set()
        local_program_hashes: set[str] = set()
        for task in tasks:
            if task.canary_hash in self._known_canaries or task.canary_hash in local_canaries:
                raise ValueError(
                    f"Duplicate canary_hash {task.canary_hash!r} detected in suite {suite_id!r}"
                )
            canonical_sha = _canonical_sha256(_strip_inert_ast_keys(task.prompt_or_ast))
            for meta_key, meta_val in task.metadata.items():
                if isinstance(meta_key, str) and meta_key.lower() == "program_sha256":
                    if (
                        not isinstance(meta_val, str)
                        or not meta_val.strip()
                        or meta_val != canonical_sha
                    ):
                        raise ValueError(
                            f"Spoofed program_sha256 mismatch for task {task.task_id!r}: "
                            f"key {meta_key!r} declared {meta_val!r} != canonical {canonical_sha!r}"
                        )
            if canonical_sha in self._known_program_hashes or canonical_sha in local_program_hashes:
                raise ValueError(
                    f"Duplicate program_hash {canonical_sha!r} detected in suite {suite_id!r}"
                )
            local_canaries.add(task.canary_hash)
            local_program_hashes.add(canonical_sha)

        self._known_canaries.update(local_canaries)
        self._known_program_hashes.update(local_program_hashes)
        state = SuiteState(
            suite_id=suite_id,
            domain=domain,
            status=SuiteStatus.ACTIVE,
            generation=generation,
            tasks=tuple(tasks),
            canary_hashes=frozenset(local_canaries),
            retirement_receipt=None,
        )
        self._suites[suite_id] = state
        return state

    def record_outcome(self, outcome: TrialOutcome) -> None:
        """Append an immutable trial outcome to history."""
        if outcome.suite_id not in self._suites:
            raise ValueError(f"Unknown suite_id {outcome.suite_id!r}")
        valid_task_ids = {t.task_id for t in self._suites[outcome.suite_id].tasks}
        if outcome.task_id not in valid_task_ids:
            raise ValueError(
                f"Unknown task_id {outcome.task_id!r} for suite {outcome.suite_id!r}"
            )
        self._outcomes.append(outcome)

    def _suite_arm_stats(
        self, suite_id: str
    ) -> dict[str, tuple[int, int, float, float]]:
        """Return {arm_id: (wins, total, sum_cost, sum_latency)} for suite_id."""
        stats: dict[str, list[Any]] = {}
        for o in self._outcomes:
            if o.suite_id != suite_id:
                continue
            entry = stats.setdefault(o.arm_id, [0, 0, 0.0, 0.0])
            entry[0] += 1 if o.passed else 0
            entry[1] += 1
            entry[2] += o.cost_usd
            entry[3] += o.latency_ms
        return {k: (v[0], v[1], v[2], v[3]) for k, v in stats.items()}

    def _calibrate_irt(self, suite_ids: Sequence[str] | None = None) -> IRTCalibrationSummary:
        """Lightweight deterministic 2PL-inspired IRT calibration over selected suites."""
        target_suites = (
            set(suite_ids) if suite_ids is not None else set(self._suites.keys())
        )
        relevant = [o for o in self._outcomes if o.suite_id in target_suites]
        arm_ids = sorted({o.arm_id for o in relevant})
        s_ids = sorted(target_suites)

        arm_abilities: dict[str, float] = {a: 0.0 for a in arm_ids}
        suite_difficulties: dict[str, float] = {s: 0.0 for s in s_ids}
        suite_discriminations: dict[str, float] = {s: 1.0 for s in s_ids}

        if not relevant:
            return IRTCalibrationSummary(
                arm_abilities=arm_abilities,
                suite_difficulties=suite_difficulties,
                suite_discriminations=suite_discriminations,
                converged=True,
                iterations=0,
            )

        # Compute empirical pass rates per arm and per suite
        for a in arm_ids:
            a_outcomes = [o for o in relevant if o.arm_id == a]
            p = sum(1 for o in a_outcomes if o.passed) / len(a_outcomes)
            p_clamped = min(0.99, max(0.01, p))
            arm_abilities[a] = math.log(p_clamped / (1.0 - p_clamped))

        for s in s_ids:
            s_outcomes = [o for o in relevant if o.suite_id == s]
            if not s_outcomes:
                continue
            p_s = sum(1 for o in s_outcomes if o.passed) / len(s_outcomes)
            p_clamped = min(0.99, max(0.01, p_s))
            suite_difficulties[s] = -math.log(p_clamped / (1.0 - p_clamped))

            # Discrimination = spread of arm pass rates on this suite
            by_arm: dict[str, list[bool]] = {}
            for o in s_outcomes:
                by_arm.setdefault(o.arm_id, []).append(o.passed)
            if len(by_arm) >= 2:
                rates = [sum(v) / len(v) for v in by_arm.values()]
                suite_discriminations[s] = max(0.0, max(rates) - min(rates))
            else:
                suite_discriminations[s] = 0.0

        return IRTCalibrationSummary(
            arm_abilities=arm_abilities,
            suite_difficulties=suite_difficulties,
            suite_discriminations=suite_discriminations,
            converged=True,
            iterations=1,
        )

    def check_saturation(self, suite_id: str) -> RetirementReceipt | None:
        """Check if suite_id has hit ceiling or lost discrimination; retire if so."""
        _validate_min_trials(self.min_trials)
        if suite_id not in self._suites:
            raise ValueError(f"Unknown suite_id {suite_id!r}")
        state = self._suites[suite_id]
        if state.status == SuiteStatus.GRAVEYARDED:
            return self._receipts.get(suite_id)

        stats = self._suite_arm_stats(suite_id)
        eligible = {
            arm: (wins, total)
            for arm, (wins, total, _, _) in stats.items()
            if total >= self.min_trials
        }
        if len(eligible) < 2:
            return None

        wlb_map = {
            arm: wilson_lower_bound(wins, total)
            for arm, (wins, total) in eligible.items()
        }
        point_map = {
            arm: wins / total for arm, (wins, total) in eligible.items()
        }
        sorted_arms = sorted(
            eligible.keys(), key=lambda a: (wlb_map[a], point_map[a]), reverse=True
        )
        top2 = sorted_arms[:2]
        top2_saturated = all(
            wlb_map[a] >= self.saturation_threshold
            or point_map[a] >= self.point_saturation
            for a in top2
        )

        irt = self._calibrate_irt([suite_id])
        disc = irt.suite_discriminations.get(suite_id, 1.0)
        low_disc = disc < self.min_discrimination

        if not (top2_saturated or low_disc):
            return None

        reason = (
            "top2_ceiling_saturation"
            if top2_saturated
            else "low_irt_discrimination"
        )
        total_trials = sum(total for _, total, _, _ in stats.values())
        retired_utc = _utc_now_iso()
        payload = {
            "suite_id": suite_id,
            "domain": state.domain,
            "reason": reason,
            "top_arms": list(top2),
            "wilson_lower_bounds": wlb_map,
            "discrimination": disc,
            "total_trials": total_trials,
            "retired_utc": retired_utc,
        }
        receipt_sha256 = _canonical_sha256(payload)
        receipt = RetirementReceipt(
            suite_id=suite_id,
            domain=state.domain,
            reason=reason,
            top_arms=tuple(top2),
            wilson_lower_bounds=wlb_map,
            discrimination=disc,
            total_trials=total_trials,
            retired_utc=retired_utc,
            receipt_sha256=receipt_sha256,
        )
        self._receipts[suite_id] = receipt
        self._suites[suite_id] = SuiteState(
            suite_id=state.suite_id,
            domain=state.domain,
            status=SuiteStatus.GRAVEYARDED,
            generation=state.generation,
            tasks=state.tasks,
            canary_hashes=state.canary_hashes,
            retirement_receipt=receipt.to_dict(),
        )

        if (
            self.pivot_controller is not None
            and self.pivot_controller.state == PivotState.RUNNING
        ):
            self.pivot_controller.request_pivot(
                PivotEvent(
                    kind=PivotEventKind.ASSUMPTION_FALSIFIED,
                    severity=PivotSeverity.HIGH,
                    source_id=f"frontier_arena_v2:{suite_id}",
                    evidence_hash=receipt_sha256,
                    reason=f"Suite {suite_id} saturated ({reason}); graveyarded.",
                )
            )
        return receipt

    def check_non_ceiling(self, suite_id: str | None = None) -> dict[str, Any]:
        """Non-ceiling gate: returns active/graveyarded status and whether any active suite remains."""
        if suite_id is not None:
            receipt = self.check_saturation(suite_id)
            state = self._suites[suite_id]
            return {
                "suite_id": suite_id,
                "status": state.status.value,
                "non_ceiling_ok": state.status == SuiteStatus.ACTIVE,
                "retirement_receipt": receipt.to_dict() if receipt else None,
            }
        for s in list(self._suites.values()):
            if s.status == SuiteStatus.ACTIVE:
                self.check_saturation(s.suite_id)
        active = [s for s in self._suites.values() if s.status == SuiteStatus.ACTIVE]
        return {
            "active_suites": [s.suite_id for s in active],
            "non_ceiling_ok": len(active) > 0,
        }

    @staticmethod
    def _validate_replenishment_votes(verifier_votes: Sequence[Vote] | None) -> None:
        """Validate diverse-model approval quorum before mutating arena state."""
        if not verifier_votes:
            raise ValueError(
                "Replenishment quorum failed: verifier_votes is required"
            )
        ballot = QuorumBallot(min_voters=2, require_diverse_models=True)
        for v in verifier_votes:
            normalized_vote = Vote(
                voter_id=v.voter_id,
                model_family=_normalize_model_family(v.model_family),
                choice=v.choice,
                rationale=v.rationale,
            )
            ballot.record_vote(normalized_vote)
        quorum_res = ballot.tally()
        if (
            quorum_res.outcome != BallotOutcome.CONSENSUS
            or (quorum_res.winner or "").strip().upper() != "APPROVE"
        ):
            raise ValueError(
                f"Replenishment quorum failed: outcome={quorum_res.outcome.value}, "
                f"winner={quorum_res.winner!r}, reason={quorum_res.reason}"
            )

    def _would_saturate(
        self, suite_id: str, extra_outcomes: Sequence[TrialOutcome]
    ) -> bool:
        """Read-only saturation check for suite_id if extra_outcomes were recorded."""
        min_trials = _validate_min_trials(self.min_trials)
        state = self._suites[suite_id]
        if state.status != SuiteStatus.ACTIVE:
            return False

        stats: dict[str, list[int]] = {}
        for o in self._outcomes:
            if o.suite_id == suite_id:
                entry = stats.setdefault(o.arm_id, [0, 0])
                entry[0] += 1 if o.passed else 0
                entry[1] += 1
        for o in extra_outcomes:
            if o.suite_id == suite_id:
                entry = stats.setdefault(o.arm_id, [0, 0])
                entry[0] += 1 if o.passed else 0
                entry[1] += 1

        eligible = {
            arm: (wins, total)
            for arm, (wins, total) in stats.items()
            if total >= min_trials
        }
        if len(eligible) < 2:
            return False

        wlb_map = {
            arm: wilson_lower_bound(wins, total)
            for arm, (wins, total) in eligible.items()
        }
        point_map = {arm: wins / total for arm, (wins, total) in eligible.items()}
        sorted_arms = sorted(
            eligible.keys(), key=lambda a: (wlb_map[a], point_map[a]), reverse=True
        )
        top2 = sorted_arms[:2]
        top2_saturated = all(
            wlb_map[a] >= self.saturation_threshold
            or point_map[a] >= self.point_saturation
            for a in top2
        )
        all_rates = [wins / total for wins, total in stats.values() if total > 0]
        disc = max(0.0, max(all_rates) - min(all_rates)) if len(all_rates) >= 2 else 0.0
        low_disc = disc < self.min_discrimination
        return top2_saturated or low_disc

    def replenish_suite(
        self,
        retired_suite_id: str,
        *,
        verifier_votes: Sequence[Vote] | None = None,
    ) -> SuiteState:
        """Replenish a GRAVEYARDED suite with ZPD-calibrated, witness-verified tasks."""
        if retired_suite_id not in self._suites:
            raise ValueError(f"Unknown suite_id {retired_suite_id!r}")
        retired = self._suites[retired_suite_id]
        if retired.status != SuiteStatus.GRAVEYARDED:
            raise ValueError(
                f"Suite {retired_suite_id!r} must be GRAVEYARDED before replenishment, got {retired.status.value}"
            )

        self._validate_replenishment_votes(verifier_votes)

        new_gen = retired.generation + 1
        new_suite_id = f"{retired_suite_id}_gen{new_gen}"
        retired_stats = self._suite_arm_stats(retired_suite_id)
        total_wins = sum(w for w, _, _, _ in retired_stats.values())
        total_trials = sum(t for _, t, _, _ in retired_stats.values())
        recent_solve_rate = (total_wins / total_trials) if total_trials > 0 else 0.85
        azr_tasks: list[AZRTask] = self._proposer.propose_batch(
            generation=new_gen,
            batch_size=3,
            recent_solve_rate=recent_solve_rate,
            excluded_program_hashes=self._known_program_hashes,
        )

        arena_tasks: list[ArenaTask] = []
        low_d, high_d = self.zpd_band
        for idx, azr in enumerate(azr_tasks):
            # Verify witness solvability via AdversarialTestVerifier
            if azr.task_type == "deduction":
                witness = azr.expected_output
            elif azr.task_type == "abduction":
                witness = azr.inputs
            else:
                witness = azr.program_ast
            verdict = self._verifier.verify_solution(azr, witness)
            if not verdict.passed:
                raise RuntimeError(
                    f"Proposed task {azr.task_id} failed witness verification: {verdict.reason}"
                )

            norm_diff = min(
                high_d,
                max(low_d, low_d + ((azr.difficulty - 1) / 4.0) * (high_d - low_d)),
            )
            salt = f"{self.seed}:{new_suite_id}:{azr.task_id}:{idx}"
            canary_hash = _canonical_sha256(
                {"program_sha": azr.sha256, "contamination_canary": salt}
            )
            program_ast = azr.to_dict()["program_ast"]
            canonical_prog_sha = _canonical_sha256(_strip_inert_ast_keys(program_ast))
            arena_tasks.append(
                ArenaTask(
                    task_id=f"{new_suite_id}_t{idx}",
                    suite_id=new_suite_id,
                    domain=retired.domain,
                    difficulty=norm_diff,
                    canary_hash=canary_hash,
                    prompt_or_ast=program_ast,
                    witness_solution=witness if not hasattr(witness, "op") else program_ast,
                    metadata={
                        "contamination_canary": salt,
                        "program_sha256": canonical_prog_sha,
                        "azr_difficulty": azr.difficulty,
                        "azr_task_type": azr.task_type,
                        "parent_suite": retired_suite_id,
                    },
                )
            )

        return self.register_suite(
            suite_id=new_suite_id,
            domain=retired.domain,
            tasks=arena_tasks,
            generation=new_gen,
        )

    def step_lifecycle(
        self,
        outcomes: Sequence[TrialOutcome],
        *,
        verifier_votes: Sequence[Vote] | None = None,
    ) -> dict[str, Any]:
        """Atomically validate, record outcomes, check saturation, and replenish newly retired suites."""
        touched: list[str] = []
        for o in outcomes:
            if o.suite_id not in self._suites:
                raise ValueError(f"Unknown suite_id {o.suite_id!r}")
            valid_task_ids = {t.task_id for t in self._suites[o.suite_id].tasks}
            if o.task_id not in valid_task_ids:
                raise ValueError(
                    f"Unknown task_id {o.task_id!r} for suite {o.suite_id!r}"
                )
            if o.suite_id not in touched:
                touched.append(o.suite_id)

        # Preflight saturation & quorum validation BEFORE mutating _outcomes or suite status
        if any(self._would_saturate(sid, outcomes) for sid in touched):
            self._validate_replenishment_votes(verifier_votes)

        for o in outcomes:
            self.record_outcome(o)

        retired_receipts: list[dict[str, Any]] = []
        replenished_suites: list[str] = []
        for sid in touched:
            was_active = self._suites[sid].status == SuiteStatus.ACTIVE
            receipt = self.check_saturation(sid)
            if was_active and receipt is not None:
                retired_receipts.append(receipt.to_dict())
                new_state = self.replenish_suite(sid, verifier_votes=verifier_votes)
                replenished_suites.append(new_state.suite_id)

        return {
            "recorded_count": len(outcomes),
            "retired_receipts": retired_receipts,
            "replenished_suites": replenished_suites,
        }

    def compute_leaderboard(
        self,
        *,
        honesty_tag: str = "unit_verified",
        run_receipt: dict[str, Any] | None = None,
        max_budget_ratio: float = 0.05,
    ) -> FrontierLeaderboard:
        """Compute Pareto + Elo + IRT leaderboard strictly over ACTIVE suites."""
        active_ids = [
            sid for sid, st in self._suites.items() if st.status == SuiteStatus.ACTIVE
        ]
        retired_count = sum(
            1 for st in self._suites.values() if st.status == SuiteStatus.GRAVEYARDED
        )
        active_set = set(active_ids)
        active_outcomes = [o for o in self._outcomes if o.suite_id in active_set]

        by_arm: dict[str, list[TrialOutcome]] = {}
        for o in active_outcomes:
            by_arm.setdefault(o.arm_id, []).append(o)

        # Enforce token budget parity across arms when >= 2 arms report tokens > 0
        arm_total_tokens = {
            arm_id: sum(o.total_tokens for o in outs)
            for arm_id, outs in by_arm.items()
        }
        nonzero_tokens = [tok for tok in arm_total_tokens.values() if tok > 0]
        disqualified_arms: set[str] = set()
        if len(nonzero_tokens) >= 2:
            baseline_tokens = min(nonzero_tokens)
            for arm_id, total_tok in arm_total_tokens.items():
                if total_tok > 0:
                    ok_parity, _ = check_budget_parity(
                        total_tok, baseline_tokens, max_ratio=max_budget_ratio
                    )
                    if not ok_parity:
                        disqualified_arms.add(arm_id)

        irt_active = self._calibrate_irt(active_ids)
        raw_entries: list[ParetoEntry] = []
        for arm_id, outs in sorted(by_arm.items()):
            if arm_id in disqualified_arms:
                continue
            wins = sum(1 for o in outs if o.passed)
            n = len(outs)
            quality = wins / n if n else 0.0
            mean_cost = sum(o.cost_usd for o in outs) / n if n else 0.0
            mean_lat = sum(o.latency_ms for o in outs) / n if n else 0.0
            theta = irt_active.arm_abilities.get(arm_id, 0.0)
            elo = 1000.0 + (400.0 / math.log(10.0)) * theta
            raw_entries.append(
                ParetoEntry(
                    arm_id=arm_id,
                    elo_rating=elo,
                    quality_score=quality,
                    mean_cost_usd=mean_cost,
                    mean_latency_ms=mean_lat,
                    is_pareto_optimal=False,
                    trials_count=n,
                )
            )

        # Pareto optimality: maximize quality_score, minimize mean_cost_usd, minimize mean_latency_ms
        final_entries: list[ParetoEntry] = []
        for e in raw_entries:
            dominated = any(
                (
                    other.arm_id != e.arm_id
                    and other.quality_score >= e.quality_score
                    and other.mean_cost_usd <= e.mean_cost_usd
                    and other.mean_latency_ms <= e.mean_latency_ms
                    and (
                        other.quality_score > e.quality_score
                        or other.mean_cost_usd < e.mean_cost_usd
                        or other.mean_latency_ms < e.mean_latency_ms
                    )
                )
                for other in raw_entries
            )
            final_entries.append(
                ParetoEntry(
                    arm_id=e.arm_id,
                    elo_rating=e.elo_rating,
                    quality_score=e.quality_score,
                    mean_cost_usd=e.mean_cost_usd,
                    mean_latency_ms=e.mean_latency_ms,
                    is_pareto_optimal=not dominated,
                    trials_count=e.trials_count,
                )
            )

        final_entries.sort(key=lambda x: (-x.elo_rating, x.mean_cost_usd, x.arm_id))
        irt_summary = self._calibrate_irt(active_ids)
        generated_utc = _utc_now_iso()
        prov_sha = _canonical_sha256(
            {
                "active_suites": sorted(active_ids),
                "retired_count": retired_count,
                "honesty_tag": honesty_tag,
                "entries": [e.to_dict() for e in final_entries],
            }
        )
        return FrontierLeaderboard(
            active_suites_count=len(active_ids),
            retired_saturated_count=retired_count,
            honesty_tag=honesty_tag,
            entries=tuple(final_entries),
            irt_summary=irt_summary,
            generated_utc=generated_utc,
            provenance_sha256=prov_sha,
            run_receipt=run_receipt,
        )

    def evaluate_monotonic_gate(
        self,
        baseline_arm: str,
        candidate_arm: str,
        *,
        alpha: float = 0.05,
        p1: float = 0.85,
        required_domains: Sequence[str] = (),
        require_strict_gain: bool = False,
    ) -> dict[str, Any]:
        """Evaluate monotonic non-regression gate over ACTIVE suites using paired SymmetricEProcess."""
        active_suites = {
            sid: st for sid, st in self._suites.items() if st.status == SuiteStatus.ACTIVE
        }
        base_outcomes = [
            o for o in self._outcomes if o.suite_id in active_suites and o.arm_id == baseline_arm
        ]
        cand_outcomes = [
            o for o in self._outcomes if o.suite_id in active_suites and o.arm_id == candidate_arm
        ]

        critical_checks_ok = True
        critical_regressions: list[str] = []

        if not cand_outcomes:
            critical_checks_ok = False
            critical_regressions.append("missing_candidate_outcomes")

        if any(o.critical_checks_ok is False for o in cand_outcomes):
            critical_checks_ok = False
            critical_regressions.append("candidate_critical_checks_failed")

        cand_domains = {active_suites[o.suite_id].domain for o in cand_outcomes}
        for dom in required_domains:
            if dom not in cand_domains:
                critical_checks_ok = False
                critical_regressions.append(f"missing_required_domain:{dom}")

        base_by_task: dict[tuple[str, str], list[TrialOutcome]] = {}
        for o in base_outcomes:
            base_by_task.setdefault((o.suite_id, o.task_id), []).append(o)

        cand_by_task: dict[tuple[str, str], list[TrialOutcome]] = {}
        for o in cand_outcomes:
            cand_by_task.setdefault((o.suite_id, o.task_id), []).append(o)

        missing_tasks = sorted(set(base_by_task.keys()) - set(cand_by_task.keys()))
        if missing_tasks:
            critical_checks_ok = False
            for sid, tid in missing_tasks:
                critical_regressions.append(f"missing_candidate_task:{sid}:{tid}")

        wins = 0
        losses = 0
        ties = 0
        domain_pairs: dict[str, list[int]] = {}
        for key in sorted(set(base_by_task.keys()) & set(cand_by_task.keys())):
            dom = active_suites[key[0]].domain
            dp = domain_pairs.setdefault(dom, [0, 0, 0])
            for base_o, cand_o in zip(base_by_task[key], cand_by_task[key]):
                if cand_o.passed and not base_o.passed:
                    wins += 1
                    dp[0] += 1
                elif base_o.passed and not cand_o.passed:
                    losses += 1
                    dp[1] += 1
                else:
                    ties += 1
                    dp[2] += 1

        ep = SymmetricEProcess(alpha=alpha, p1=p1)
        ep.update(wins=wins, losses=losses, ties=ties)
        e_regression_triggered = ep.demote_ready
        e_improvement_certified = ep.promote_ready
        if e_regression_triggered:
            critical_regressions.append("e_value_regression_rejected")

        def _metrics(outs: Sequence[TrialOutcome]) -> tuple[float, float]:
            if not outs:
                return (0.0, 0.0)
            pass_rate = sum(1 for o in outs if o.passed) / len(outs)
            mean_latency_ms = sum(o.latency_ms for o in outs) / len(outs)
            speed = 1000.0 / max(mean_latency_ms, 1e-3)
            mean_cost_usd = sum(o.cost_usd for o in outs) / len(outs)
            pareto_capability = (pass_rate * speed) / max(mean_cost_usd, 1e-6)
            return (pass_rate, pareto_capability)

        baseline_pass_rate, baseline_pareto_capability = _metrics(base_outcomes)
        candidate_pass_rate, candidate_pareto_capability = _metrics(cand_outcomes)
        pareto_delta = round(candidate_pareto_capability - baseline_pareto_capability, 12)
        if candidate_pass_rate + 1e-9 < baseline_pass_rate:
            critical_regressions.append("aggregate_pass_rate_drop")

        active_domains = sorted({st.domain for st in active_suites.values()})
        required_domain_set = set(required_domains)
        domain_breakdown: dict[str, dict[str, Any]] = {}
        for dom in active_domains:
            d_base = [o for o in base_outcomes if active_suites[o.suite_id].domain == dom]
            d_cand = [o for o in cand_outcomes if active_suites[o.suite_id].domain == dom]
            dw, dl, dt = domain_pairs.get(dom, [0, 0, 0])
            domain_breakdown[dom] = {
                "baseline_pass_rate": (
                    sum(1 for o in d_base if o.passed) / len(d_base) if d_base else 0.0
                ),
                "candidate_pass_rate": (
                    sum(1 for o in d_cand if o.passed) / len(d_cand) if d_cand else 0.0
                ),
                "baseline_trials": len(d_base),
                "candidate_trials": len(d_cand),
                "critical_checks_ok": all(o.critical_checks_ok for o in d_cand)
                and (dom not in required_domain_set or bool(d_cand)),
                "wins": dw,
                "losses": dl,
                "ties": dt,
            }

        regressed = (not critical_checks_ok) or bool(critical_regressions) or e_regression_triggered
        monotonic_improvement = (
            critical_checks_ok
            and (not regressed)
            and (candidate_pass_rate > baseline_pass_rate + 1e-9 or wins > losses)
        )
        if not critical_checks_ok:
            verdict = "REJECT_CRITICAL"
            exit_code = 2
        elif regressed:
            verdict = "REJECT_REGRESSION"
            exit_code = 1
        elif monotonic_improvement:
            verdict = "MONOTONIC_IMPROVEMENT"
            exit_code = 0
        else:
            verdict = "HOLD_NON_REGRESSING"
            exit_code = 1 if require_strict_gain else 0

        result: dict[str, Any] = {
            "baseline_arm": baseline_arm,
            "candidate_arm": candidate_arm,
            "critical_checks_ok": critical_checks_ok,
            "regressed": regressed,
            "monotonic_improvement": monotonic_improvement,
            "verdict": verdict,
            "exit_code": exit_code,
            "baseline_pass_rate": baseline_pass_rate,
            "candidate_pass_rate": candidate_pass_rate,
            "baseline_pareto_capability": baseline_pareto_capability,
            "candidate_pareto_capability": candidate_pareto_capability,
            "pareto_delta": pareto_delta,
            "wins": wins,
            "losses": losses,
            "ties": ties,
            "e_value_regression": ep.demotion_e_value,
            "e_value_improvement": ep.promotion_e_value,
            "e_value_threshold": ep.threshold,
            "e_regression_triggered": e_regression_triggered,
            "e_improvement_certified": e_improvement_certified,
            "domain_breakdown": domain_breakdown,
            "critical_regressions": critical_regressions,
        }
        result["receipt_sha256"] = _canonical_sha256(result)
        return result

    def run_self_test(self) -> dict[str, Any]:
        """Deterministic multi-round ceiling -> graveyard -> ZPD replenishment -> Pareto leaderboard."""
        t0 = ArenaTask(
            task_id="seed_t0",
            suite_id="suite_alpha",
            domain="reasoning",
            difficulty=0.5,
            canary_hash=_canonical_sha256({"seed": self.seed, "t": 0}),
            prompt_or_ast={"op": "CONST", "value": 1},
            witness_solution=1,
            metadata={"contamination_canary": "seed_0"},
        )
        self.register_suite("suite_alpha", "reasoning", [t0], generation=0)

        # Round 1: saturate suite_alpha with top-2 arms >= 0.95 over >= min_trials
        outcomes_r1: list[TrialOutcome] = []
        for i in range(self.min_trials):
            outcomes_r1.append(
                TrialOutcome("arm_a", "suite_alpha", "seed_t0", True, 0.01, 100.0, "gemini")
            )
            outcomes_r1.append(
                TrialOutcome("arm_b", "suite_alpha", "seed_t0", True, 0.02, 120.0, "gpt")
            )
        step1 = self.step_lifecycle(
            outcomes_r1,
            verifier_votes=[
                Vote(
                    voter_id="verifier_alpha",
                    model_family="gemini",
                    choice="APPROVE",
                    rationale="ZPD difficulty and witness verified.",
                ),
                Vote(
                    voter_id="verifier_beta",
                    model_family="gpt",
                    choice="APPROVE",
                    rationale="Contamination canary unique.",
                ),
            ],
        )

        # Round 2: record outcomes on replenished suite
        new_sid = step1["replenished_suites"][0]
        new_task_id = self._suites[new_sid].tasks[0].task_id
        outcomes_r2 = [
            TrialOutcome("arm_a", new_sid, new_task_id, True, 0.01, 90.0, "gemini"),
            TrialOutcome("arm_b", new_sid, new_task_id, False, 0.02, 110.0, "gpt"),
        ]
        step2 = self.step_lifecycle(outcomes_r2)
        lb = self.compute_leaderboard(honesty_tag="unit_verified")
        return {
            "step1": step1,
            "step2": step2,
            "leaderboard": lb.to_dict(),
        }


if __name__ == "__main__":
    arena = FrontierArenaV2()
    result = arena.run_self_test()
    print(json.dumps(result, indent=2))
