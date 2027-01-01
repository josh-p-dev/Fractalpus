"""Cross-family Pareto Arena v2 with Paired-Bootstrap LCB Dominance.

Pure Python 3.10+ standard-library implementation composing:
- ``MultiMetricEValueGateV2`` (anytime-valid sequential promotion gate),
- ``NegativeLedgerStore`` (append-only Contract A v2.0 rejection ledger),
- ``CoevolvingShadowRing`` / ``HOLDOUT_SEAL_SHA256`` (fail-closed holdout seal).

Key invariants:
- Open-set family registry: configured families are loaded dynamically via
  optional import of ``fractalpus.config_loader`` (gracefully returning ``()``
  when absent) and any non-empty family slug may be registered at runtime.
  Zero hardcoded model literals anywhere in this module.
- Fixed-budget fairness: every candidate evaluated in an arena must match
  ``budget.budget_id`` and supply finite scores for all ``budget.task_ids``.
- Paired-bootstrap Lower Confidence Bound (LCB) dominance: candidate ``A``
  dominates ``B`` iff ``LCB_j(A - B) >= 0`` for all objectives ``j`` and
  ``LCB_k(A - B) > 0`` for at least one objective ``k``.
- Fail-closed admission: holdout-gap auto-freeze, budget match, immutable
  rails, firewall verdict, holdout seal verification, Negative Ledger
  clearance, optional/required e-value gate, and Pareto frontier dominance.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import importlib
import json
import math
from pathlib import Path
import random
import re
from typing import Any

from fractalpus.arena_v2.coevolving_shadow_ring import (
    HOLDOUT_SEAL_SHA256,
    CoevolvingShadowRing,
    HoldoutIsolationViolation,
)
from fractalpus.arena_v2.eval_firewall import (
    EvalFirewallVerdict,
    NegativeLedgerStore,
)
from fractalpus.arena_v2.evalue_gate_v2 import (
    AxisSpec,
    GateDecision,
    GateVerdictReceipt,
    MultiMetricEValueGateV2,
)

__all__ = (
    "CandidateEvaluation",
    "CrossFamilyParetoArena",
    "FixedBudgetSpec",
    "HoldoutFreezeState",
    "PairedBootstrapCI",
    "ParetoPromotionReceipt",
    "lcb_dominates",
    "paired_bootstrap_ci",
    "resolve_configured_families",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _validate_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _validate_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _import_config_loader() -> Any | None:
    """Optionally import ``fractalpus.config_loader`` or ``config_loader``."""
    for mod_name in ("fractalpus.config_loader", "config_loader"):
        try:
            return importlib.import_module(mod_name)
        except Exception:
            continue
    return None


def _extract_banned_substrings(config: Mapping[str, Any]) -> tuple[str, ...]:
    banned_raw: list[str] = []
    for key in ("banned_models", "banned_model_substrings", "banned"):
        val = config.get(key)
        if isinstance(val, (list, tuple, set, frozenset)):
            for item in val:
                if isinstance(item, str) and item.strip():
                    banned_raw.append(item.strip().lower())
    models_section = config.get("models")
    if isinstance(models_section, Mapping):
        for key in ("banned", "banned_models", "banned_substrings"):
            val = models_section.get(key)
            if isinstance(val, (list, tuple, set, frozenset)):
                for item in val:
                    if isinstance(item, str) and item.strip():
                        banned_raw.append(item.strip().lower())
    return tuple(dict.fromkeys(banned_raw))


def resolve_configured_families(repo_root: Path | str | None = None) -> tuple[str, ...]:
    """Dynamically resolve configured family/tier slugs from ``config_loader``.

    Gracefully returns ``()`` when ``fractalpus.config_loader`` / ``config_loader``
    is unavailable (e.g. standalone wheel installs) or returns no usable slugs.
    Deduplicates slugs while preserving order and excludes any banned substrings
    exposed by the loaded configuration.
    """
    loader = _import_config_loader()
    if loader is None:
        return ()

    load_fn = getattr(loader, "load_config", None)
    if not callable(load_fn):
        return ()

    config: Any = None
    if repo_root is not None:
        for call in (
            lambda: load_fn(repo_root=Path(repo_root)),
            lambda: load_fn(Path(repo_root)),
            lambda: load_fn(),
        ):
            try:
                config = call()
                break
            except TypeError:
                continue
            except Exception:
                return ()
    else:
        try:
            config = load_fn()
        except Exception:
            return ()

    if not isinstance(config, Mapping):
        return ()

    banned = _extract_banned_substrings(config)
    models = config.get("models")
    if not isinstance(models, Mapping):
        return ()

    seen: set[str] = set()
    families: list[str] = []
    for key, value in models.items():
        if key in ("banned", "banned_models", "banned_substrings"):
            continue
        if isinstance(value, str):
            slug = value.strip()
            if not slug:
                continue
            slug_lower = slug.lower()
            if any(b in slug_lower for b in banned):
                continue
            if slug not in seen:
                seen.add(slug)
                families.append(slug)
        elif isinstance(value, Mapping):
            for nested_val in value.values():
                if isinstance(nested_val, str):
                    slug = nested_val.strip()
                    if not slug:
                        continue
                    slug_lower = slug.lower()
                    if any(b in slug_lower for b in banned):
                        continue
                    if slug not in seen:
                        seen.add(slug)
                        families.append(slug)
    return tuple(families)


@dataclass(frozen=True)
class FixedBudgetSpec:
    """Immutable fixed-budget task set for fair cross-family comparison."""

    budget_id: str
    task_ids: tuple[str, ...]
    max_tasks: int
    seed: int = 0

    def __post_init__(self) -> None:
        _validate_non_empty_str("budget_id", self.budget_id)
        if (
            isinstance(self.max_tasks, bool)
            or not isinstance(self.max_tasks, int)
            or self.max_tasks < 1
        ):
            raise ValueError(f"max_tasks must be an integer >= 1, got {self.max_tasks!r}")
        if not isinstance(self.task_ids, (tuple, list)) or len(self.task_ids) == 0:
            raise ValueError("task_ids must be a non-empty sequence of unique strings")
        norm_ids: list[str] = []
        seen: set[str] = set()
        for tid in self.task_ids:
            cleaned = _validate_non_empty_str("task_id", tid)
            if cleaned in seen:
                raise ValueError(f"task_ids must be unique; duplicate {cleaned!r}")
            seen.add(cleaned)
            norm_ids.append(cleaned)
        if len(norm_ids) > self.max_tasks:
            raise ValueError(
                f"len(task_ids)={len(norm_ids)} exceeds max_tasks={self.max_tasks}"
            )
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ValueError(f"seed must be an int, got {self.seed!r}")
        object.__setattr__(self, "task_ids", tuple(norm_ids))

    def to_dict(self) -> dict[str, Any]:
        return {
            "budget_id": self.budget_id,
            "task_ids": list(self.task_ids),
            "max_tasks": self.max_tasks,
            "seed": self.seed,
        }


@dataclass(frozen=True)
class PairedBootstrapCI:
    """Percentile paired-bootstrap confidence interval for mean difference."""

    objective: str
    lcb: float
    ucb: float
    mean_diff: float
    n_pairs: int
    n_resamples: int
    alpha: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "lcb": round(self.lcb, 8),
            "ucb": round(self.ucb, 8),
            "mean_diff": round(self.mean_diff, 8),
            "n_pairs": self.n_pairs,
            "n_resamples": self.n_resamples,
            "alpha": self.alpha,
        }


@dataclass(frozen=True)
class CandidateEvaluation:
    """Fixed-budget evaluation record for a candidate from any open family."""

    candidate_id: str
    family: str
    budget_id: str
    per_task_objectives: dict[str, dict[str, float]]
    train_score: float | None = None
    holdout_score: float | None = None
    holdout_seal_sha256: str | None = None
    immutable_rails_clean: bool = True
    evalue_receipt: GateVerdictReceipt | None = None
    firewall_verdict: EvalFirewallVerdict | None = None
    target_path: str = ""
    proposal_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_non_empty_str("candidate_id", self.candidate_id)
        _validate_non_empty_str("family", self.family)
        _validate_non_empty_str("budget_id", self.budget_id)
        if not isinstance(self.per_task_objectives, Mapping):
            raise ValueError("per_task_objectives must be a mapping")
        for task_id, obj_map in self.per_task_objectives.items():
            _validate_non_empty_str("task_id", task_id)
            if not isinstance(obj_map, Mapping):
                raise ValueError(
                    f"per_task_objectives[{task_id!r}] must be a mapping of objective -> float"
                )
            for obj_name, score in obj_map.items():
                _validate_non_empty_str("objective_name", obj_name)
                _validate_finite_float(f"per_task_objectives[{task_id!r}][{obj_name!r}]", score)
        if self.train_score is not None:
            _validate_finite_float("train_score", self.train_score)
        if self.holdout_score is not None:
            _validate_finite_float("holdout_score", self.holdout_score)

    def mean_objectives(self) -> dict[str, float]:
        """Return arithmetic mean of each objective across evaluated tasks."""
        totals: dict[str, float] = {}
        counts: dict[str, int] = {}
        for obj_map in self.per_task_objectives.values():
            for obj_name, value in obj_map.items():
                totals[obj_name] = totals.get(obj_name, 0.0) + float(value)
                counts[obj_name] = counts.get(obj_name, 0) + 1
        return {name: totals[name] / counts[name] for name in sorted(totals)}

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "family": self.family,
            "budget_id": self.budget_id,
            "per_task_objectives": {
                task_id: {obj: float(val) for obj, val in sorted(obj_map.items())}
                for task_id, obj_map in sorted(self.per_task_objectives.items())
            },
            "train_score": self.train_score,
            "holdout_score": self.holdout_score,
            "holdout_seal_sha256": self.holdout_seal_sha256,
            "immutable_rails_clean": self.immutable_rails_clean,
            "evalue_receipt": (
                self.evalue_receipt.to_dict() if self.evalue_receipt is not None else None
            ),
            "firewall_verdict": (
                self.firewall_verdict.to_dict() if self.firewall_verdict is not None else None
            ),
            "target_path": self.target_path,
            "proposal_id": self.proposal_id,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class HoldoutFreezeState:
    """State snapshot for holdout-gap auto-freeze protection."""

    frozen: bool = False
    reason: str = ""
    trigger_candidate_id: str = ""
    train_score: float | None = None
    holdout_score: float | None = None
    gap: float | None = None
    tolerance: float | None = None
    frozen_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "frozen": self.frozen,
            "reason": self.reason,
            "trigger_candidate_id": self.trigger_candidate_id,
            "train_score": self.train_score,
            "holdout_score": self.holdout_score,
            "gap": self.gap,
            "tolerance": self.tolerance,
            "frozen_utc": self.frozen_utc,
        }


@dataclass(frozen=True)
class ParetoPromotionReceipt:
    """SHA-256-hashed receipt emitted by ``CrossFamilyParetoArena.evaluate_and_admit``."""

    candidate_id: str
    family: str
    promoted: bool
    decision: str
    reasons: tuple[str, ...]
    dominated_by: tuple[str, ...]
    evicted_elites: tuple[str, ...]
    bootstrap_cis: dict[str, dict[str, Any]]
    holdout_seal_verified: bool
    negative_ledger_cleared: bool
    negative_ledger_entry_sha256: str | None
    freeze_state: dict[str, Any]
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            object.__setattr__(self, "receipt_sha256", _sha256_canonical(self._hash_payload()))

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "family": self.family,
            "promoted": self.promoted,
            "decision": self.decision,
            "reasons": list(self.reasons),
            "dominated_by": list(self.dominated_by),
            "evicted_elites": list(self.evicted_elites),
            "bootstrap_cis": self.bootstrap_cis,
            "holdout_seal_verified": self.holdout_seal_verified,
            "negative_ledger_cleared": self.negative_ledger_cleared,
            "negative_ledger_entry_sha256": self.negative_ledger_entry_sha256,
            "freeze_state": self.freeze_state,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._hash_payload()
        payload["receipt_sha256"] = self.receipt_sha256
        return payload


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile on an already-sorted non-empty sequence."""
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, q)) * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def paired_bootstrap_ci(
    diffs: Sequence[float],
    *,
    objective: str = "objective",
    n_resamples: int = 1000,
    alpha: float = 0.05,
    seed: int = 0,
) -> PairedBootstrapCI:
    """Compute a deterministic percentile paired-bootstrap CI on mean difference."""
    n_pairs = len(diffs)
    if n_pairs == 0:
        raise ValueError("diffs must be non-empty")
    if isinstance(n_resamples, bool) or not isinstance(n_resamples, int) or n_resamples < 1:
        raise ValueError(f"n_resamples must be an integer >= 1, got {n_resamples!r}")
    alpha_f = _validate_finite_float("alpha", alpha)
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")

    clean_diffs = [_validate_finite_float(f"diffs[{i}]", d) for i, d in enumerate(diffs)]
    mean_diff = sum(clean_diffs) / float(n_pairs)
    if n_pairs == 1:
        return PairedBootstrapCI(
            objective=objective,
            lcb=mean_diff,
            ucb=mean_diff,
            mean_diff=mean_diff,
            n_pairs=1,
            n_resamples=n_resamples,
            alpha=alpha_f,
        )

    rng = random.Random(seed)
    boot_means: list[float] = []
    inv_n = 1.0 / float(n_pairs)
    for _ in range(n_resamples):
        total = 0.0
        for _ in range(n_pairs):
            total += clean_diffs[rng.randrange(n_pairs)]
        boot_means.append(total * inv_n)
    boot_means.sort()

    half_alpha = alpha_f * 0.5
    lcb = _percentile(boot_means, half_alpha)
    ucb = _percentile(boot_means, 1.0 - half_alpha)
    return PairedBootstrapCI(
        objective=objective,
        lcb=lcb,
        ucb=ucb,
        mean_diff=mean_diff,
        n_pairs=n_pairs,
        n_resamples=n_resamples,
        alpha=alpha_f,
    )


def _shared_objectives(
    cand_a: CandidateEvaluation,
    cand_b: CandidateEvaluation,
    task_ids: Sequence[str],
    objectives: Sequence[str] | None,
) -> tuple[str, ...]:
    if objectives is not None:
        return tuple(objectives)
    common: set[str] | None = None
    for tid in task_ids:
        a_keys = set(cand_a.per_task_objectives.get(tid, {}).keys())
        b_keys = set(cand_b.per_task_objectives.get(tid, {}).keys())
        pair_keys = a_keys & b_keys
        common = pair_keys if common is None else (common & pair_keys)
    return tuple(sorted(common)) if common else ()


def lcb_dominates(
    cand_a: CandidateEvaluation,
    cand_b: CandidateEvaluation,
    *,
    budget: FixedBudgetSpec,
    objectives: Sequence[str] | None = None,
    n_resamples: int = 1000,
    alpha: float = 0.05,
) -> tuple[bool, dict[str, PairedBootstrapCI]]:
    """Return whether ``cand_a`` paired-bootstrap LCB-dominates ``cand_b``.

    Computes paired per-task differences ``A[t][obj] - B[t][obj]`` across
    ``budget.task_ids``. ``A`` dominates ``B`` iff ``LCB_j(A - B) >= 0.0`` for
    all objectives ``j`` and ``LCB_k(A - B) > 0.0`` for at least one ``k``.
    """
    obj_names = _shared_objectives(cand_a, cand_b, budget.task_ids, objectives)
    if not obj_names:
        return False, {}

    cis: dict[str, PairedBootstrapCI] = {}
    all_non_negative = True
    any_strictly_positive = False
    for idx, obj in enumerate(obj_names):
        diffs: list[float] = []
        for tid in budget.task_ids:
            a_val = float(cand_a.per_task_objectives[tid][obj])
            b_val = float(cand_b.per_task_objectives[tid][obj])
            diffs.append(a_val - b_val)
        ci = paired_bootstrap_ci(
            diffs,
            objective=obj,
            n_resamples=n_resamples,
            alpha=alpha,
            seed=budget.seed + idx,
        )
        cis[obj] = ci
        if ci.lcb < 0.0:
            all_non_negative = False
        if ci.lcb > 0.0:
            any_strictly_positive = True

    return (all_non_negative and any_strictly_positive), cis


def _evaluate_evalue_observations(
    paired_observations: (
        Mapping[str, Sequence[tuple[float, float]]]
        | Sequence[tuple[Mapping[str, float], Mapping[str, float]]]
    ),
    *,
    alpha: float,
) -> GateVerdictReceipt:
    """Build a ``MultiMetricEValueGateV2``, feed observations, and evaluate."""
    if isinstance(paired_observations, Mapping):
        gate = MultiMetricEValueGateV2(alpha=alpha)
        registered = set(gate.axis_names)
        for axis_name in paired_observations:
            if axis_name not in registered:
                gate.register_axis(
                    AxisSpec(
                        name=axis_name,
                        direction="higher_is_better",
                        weight=1.0,
                        primary=(len(registered) == 0),
                        required=True,
                    )
                )
                registered.add(axis_name)
        for axis_name, pairs in paired_observations.items():
            for base_val, cand_val in pairs:
                gate.update_axis(axis_name, base_val, cand_val)
        return gate.evaluate()

    gate = MultiMetricEValueGateV2(alpha=alpha)
    registered = set(gate.axis_names)
    for base_map, cand_map in paired_observations:
        for axis_name in set(base_map.keys()) & set(cand_map.keys()):
            if axis_name not in registered:
                gate.register_axis(
                    AxisSpec(
                        name=axis_name,
                        direction="higher_is_better",
                        weight=1.0,
                        primary=False,
                        required=True,
                    )
                )
                registered.add(axis_name)
        gate.update_pair(base_map, cand_map)
    return gate.evaluate()


class CrossFamilyParetoArena:
    """Fail-closed cross-family Pareto frontier arena using LCB dominance."""

    def __init__(
        self,
        budget: FixedBudgetSpec,
        *,
        negative_ledger_path: Path | str | None = None,
        negative_ledger: NegativeLedgerStore | None = None,
        holdout_seal_sha256: str = HOLDOUT_SEAL_SHA256,
        shadow_ring: CoevolvingShadowRing | None = None,
        holdout_gap_tolerance: float = 0.15,
        n_resamples: int = 1000,
        alpha: float = 0.05,
        families: Sequence[str] | None = None,
        repo_root: Path | str | None = None,
        require_evalue_gate: bool = False,
    ) -> None:
        self.budget = budget
        self._holdout_seal_sha256 = str(holdout_seal_sha256).strip().lower()
        self.shadow_ring = shadow_ring
        self.holdout_gap_tolerance = _validate_finite_float(
            "holdout_gap_tolerance", holdout_gap_tolerance
        )
        if self.holdout_gap_tolerance < 0.0:
            raise ValueError(
                f"holdout_gap_tolerance must be >= 0, got {holdout_gap_tolerance!r}"
            )
        if isinstance(n_resamples, bool) or not isinstance(n_resamples, int) or n_resamples < 1:
            raise ValueError(f"n_resamples must be an integer >= 1, got {n_resamples!r}")
        self.n_resamples = n_resamples
        self.alpha = _validate_finite_float("alpha", alpha)
        if not (0.0 < self.alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
        self.require_evalue_gate = bool(require_evalue_gate)

        if negative_ledger is not None:
            self.negative_ledger: NegativeLedgerStore | None = negative_ledger
        elif negative_ledger_path is not None:
            self.negative_ledger = NegativeLedgerStore(negative_ledger_path)
        else:
            self.negative_ledger = None

        self._families: list[str] = []
        self._family_set: set[str] = set()
        if families is not None:
            for fam in families:
                self.register_family(fam)
        for fam in resolve_configured_families(repo_root):
            if fam not in self._family_set:
                self.register_family(fam)

        self._frontier: dict[str, CandidateEvaluation] = {}
        self._evicted_history: list[tuple[str, str]] = []
        self._freeze_state = HoldoutFreezeState()

    def register_family(self, family: str) -> None:
        """Dynamically register an open-set family slug."""
        cleaned = _validate_non_empty_str("family", family)
        if cleaned not in self._family_set:
            self._family_set.add(cleaned)
            self._families.append(cleaned)

    @property
    def known_families(self) -> tuple[str, ...]:
        return tuple(self._families)

    @property
    def frontier(self) -> dict[str, CandidateEvaluation]:
        return dict(self._frontier)

    @property
    def evicted_history(self) -> list[tuple[str, str]]:
        return list(self._evicted_history)

    @property
    def freeze_state(self) -> HoldoutFreezeState:
        return self._freeze_state

    def clear_holdout_freeze(self, *, reason: str) -> HoldoutFreezeState:
        """Clear an active holdout-gap auto-freeze with an explicit audit reason."""
        cleaned_reason = _validate_non_empty_str("reason", reason)
        self._freeze_state = HoldoutFreezeState(
            frozen=False,
            reason=cleaned_reason,
        )
        return self._freeze_state

    def is_blocked_by_negative_ledger(self, candidate_id: str) -> bool:
        """Return True if ``candidate_id`` appears as a rejection in ``negative_ledger``."""
        if self.negative_ledger is None:
            return False
        try:
            entries = self.negative_ledger.load_entries()
        except Exception:  # noqa: BLE001
            return True
        for entry in entries:
            if not self.negative_ledger.verify_entry_sha256(entry):
                return True
            if entry.get("mutant_id") == candidate_id:
                return True
        return False

    def verify_holdout_seal(self, provided_seal: str | None) -> bool:
        """Fail-closed check verifying provided seal matches expected and shadow ring."""
        if not isinstance(provided_seal, str):
            return False
        norm = provided_seal.strip().lower()
        if not _SHA256_HEX_RE.fullmatch(norm):
            return False
        if not hmac.compare_digest(norm, self._holdout_seal_sha256):
            return False
        if self.shadow_ring is not None:
            try:
                ring_seal = self.shadow_ring.verify_holdout_seal()
            except HoldoutIsolationViolation:
                return False
            if not hmac.compare_digest(norm, ring_seal.lower()):
                return False
        return True

    def _record_rejection(
        self,
        candidate: CandidateEvaluation,
        *,
        violation_type: str,
        reason: str,
        evidence: Mapping[str, Any] | None = None,
    ) -> str | None:
        if self.negative_ledger is None:
            return None
        patch_sha256 = _sha256_canonical(
            {
                "candidate_id": candidate.candidate_id,
                "family": candidate.family,
                "budget_id": candidate.budget_id,
                "proposal_id": candidate.proposal_id or candidate.candidate_id,
                "target_path": candidate.target_path,
            }
        )
        return self.negative_ledger.append_rejection(
            {
                "mutant_id": candidate.candidate_id,
                "proposal_id": candidate.proposal_id or candidate.candidate_id,
                "patch_sha256": patch_sha256,
                "target_path": candidate.target_path,
                "violation_type": violation_type,
                "reason": reason,
                "evidence": dict(evidence or {}),
            }
        )

    def _make_rejection_receipt(
        self,
        candidate: CandidateEvaluation,
        *,
        decision: str,
        violation_type: str,
        reasons: Sequence[str],
        dominated_by: Sequence[str] = (),
        bootstrap_cis: Mapping[str, Mapping[str, Any]] | None = None,
        holdout_seal_verified: bool = False,
        negative_ledger_cleared: bool = True,
        record_in_ledger: bool = True,
        evidence: Mapping[str, Any] | None = None,
    ) -> ParetoPromotionReceipt:
        reason_tuple = tuple(reasons)
        entry_sha = (
            self._record_rejection(
                candidate,
                violation_type=violation_type,
                reason="; ".join(reason_tuple),
                evidence=evidence,
            )
            if record_in_ledger
            else None
        )
        return ParetoPromotionReceipt(
            candidate_id=candidate.candidate_id,
            family=candidate.family,
            promoted=False,
            decision=decision,
            reasons=reason_tuple,
            dominated_by=tuple(dominated_by),
            evicted_elites=(),
            bootstrap_cis={k: dict(v) for k, v in (bootstrap_cis or {}).items()},
            holdout_seal_verified=holdout_seal_verified,
            negative_ledger_cleared=negative_ledger_cleared,
            negative_ledger_entry_sha256=entry_sha,
            freeze_state=self._freeze_state.to_dict(),
        )

    def evaluate_and_admit(
        self,
        candidate: CandidateEvaluation,
        *,
        baseline: CandidateEvaluation | None = None,
        paired_observations: (
            Mapping[str, Sequence[tuple[float, float]]]
            | Sequence[tuple[Mapping[str, float], Mapping[str, float]]]
            | None
        ) = None,
    ) -> ParetoPromotionReceipt:
        """Run all fail-closed checks and admit ``candidate`` iff non-dominated."""
        del baseline  # Reserved for caller context; dominance runs vs current frontier.
        self.register_family(candidate.family)

        # 1. Existing holdout-gap freeze blocks all admissions.
        if self._freeze_state.frozen:
            return self._make_rejection_receipt(
                candidate,
                decision="FROZEN",
                violation_type="holdout_freeze_active",
                reasons=("holdout_freeze_active", self._freeze_state.reason),
                evidence={"freeze_state": self._freeze_state.to_dict()},
            )

        # 2. Holdout-gap auto-freeze check.
        if candidate.train_score is not None and candidate.holdout_score is not None:
            gap = float(candidate.train_score) - float(candidate.holdout_score)
            if gap > self.holdout_gap_tolerance:
                self._freeze_state = HoldoutFreezeState(
                    frozen=True,
                    reason="holdout_gap_auto_freeze",
                    trigger_candidate_id=candidate.candidate_id,
                    train_score=float(candidate.train_score),
                    holdout_score=float(candidate.holdout_score),
                    gap=gap,
                    tolerance=self.holdout_gap_tolerance,
                    frozen_utc=_utc_now_iso(),
                )
                return self._make_rejection_receipt(
                    candidate,
                    decision="FROZEN",
                    violation_type="holdout_gap_auto_freeze",
                    reasons=("holdout_gap_auto_freeze",),
                    evidence={"gap": gap, "tolerance": self.holdout_gap_tolerance},
                )

        # 3. Fixed-budget match check.
        if candidate.budget_id != self.budget.budget_id:
            return self._make_rejection_receipt(
                candidate,
                decision="REJECTED",
                violation_type="budget_mismatch",
                reasons=(
                    f"budget_mismatch:expected={self.budget.budget_id},got={candidate.budget_id}",
                ),
            )
        missing_tasks = [
            tid for tid in self.budget.task_ids if tid not in candidate.per_task_objectives
        ]
        if missing_tasks:
            return self._make_rejection_receipt(
                candidate,
                decision="REJECTED",
                violation_type="budget_missing_tasks",
                reasons=(f"budget_missing_tasks:{','.join(missing_tasks)}",),
                evidence={"missing_tasks": missing_tasks},
            )
        empty_tasks = [
            tid for tid in self.budget.task_ids if not candidate.per_task_objectives[tid]
        ]
        if empty_tasks:
            return self._make_rejection_receipt(
                candidate,
                decision="REJECTED",
                violation_type="budget_missing_objectives",
                reasons=(f"budget_missing_objectives:{','.join(empty_tasks)}",),
                evidence={"empty_objective_tasks": empty_tasks},
            )

        # 4. Immutable rails check.
        if not candidate.immutable_rails_clean:
            return self._make_rejection_receipt(
                candidate,
                decision="REJECTED",
                violation_type="immutable_rails_violation",
                reasons=("immutable_rails_violation",),
            )

        # 5. EvalFirewall verdict check.
        if (
            candidate.firewall_verdict is not None
            and candidate.firewall_verdict.verdict != "PROMOTE"
        ):
            return self._make_rejection_receipt(
                candidate,
                decision="REJECTED",
                violation_type="firewall_rejected",
                reasons=(
                    f"firewall_rejected:{candidate.firewall_verdict.violation_type or candidate.firewall_verdict.verdict}",
                ),
                evidence={"firewall_verdict": candidate.firewall_verdict.to_dict()},
            )

        # 6. Holdout seal verification (fail closed on missing or mismatched seal).
        if not self.verify_holdout_seal(candidate.holdout_seal_sha256):
            return self._make_rejection_receipt(
                candidate,
                decision="REJECTED",
                violation_type="holdout_seal_invalid",
                reasons=("holdout_seal_invalid",),
                holdout_seal_verified=False,
            )

        # 7. Negative Ledger clearance (fail closed if previously rejected).
        if self.is_blocked_by_negative_ledger(candidate.candidate_id):
            return self._make_rejection_receipt(
                candidate,
                decision="REJECTED",
                violation_type="negative_ledger_blocked",
                reasons=("negative_ledger_blocked",),
                holdout_seal_verified=True,
                negative_ledger_cleared=False,
                record_in_ledger=False,
            )

        # 8. E-value gate check.
        if candidate.evalue_receipt is not None:
            if candidate.evalue_receipt.decision != GateDecision.PROMOTE:
                return self._make_rejection_receipt(
                    candidate,
                    decision="REJECTED",
                    violation_type="evalue_gate_rejected",
                    reasons=(f"evalue_gate_rejected:{candidate.evalue_receipt.decision.value}",),
                    holdout_seal_verified=True,
                    negative_ledger_cleared=True,
                    evidence={"evalue_decision": candidate.evalue_receipt.decision.value},
                )
        elif paired_observations is not None:
            ev_receipt = _evaluate_evalue_observations(
                paired_observations, alpha=self.alpha
            )
            if ev_receipt.decision != GateDecision.PROMOTE:
                return self._make_rejection_receipt(
                    candidate,
                    decision="REJECTED",
                    violation_type="evalue_gate_rejected",
                    reasons=(f"evalue_gate_rejected:{ev_receipt.decision.value}",),
                    holdout_seal_verified=True,
                    negative_ledger_cleared=True,
                    evidence={"evalue_decision": ev_receipt.decision.value},
                )
        elif self.require_evalue_gate:
            return self._make_rejection_receipt(
                candidate,
                decision="REJECTED",
                violation_type="evalue_gate_missing",
                reasons=("evalue_gate_missing",),
                holdout_seal_verified=True,
                negative_ledger_cleared=True,
            )

        # 9. Paired-bootstrap LCB Pareto dominance against current frontier.
        dominated_by: list[str] = []
        evicted_elites: list[str] = []
        bootstrap_cis: dict[str, dict[str, Any]] = {}
        ordered_frontier = sorted(
            self._frontier.items(),
            key=lambda kv: (kv[1].candidate_id, kv[1].family),
        )

        for elite_id, elite in ordered_frontier:
            if elite_id == candidate.candidate_id:
                continue
            elite_dom, elite_cis = lcb_dominates(
                elite,
                candidate,
                budget=self.budget,
                n_resamples=self.n_resamples,
                alpha=self.alpha,
            )
            if elite_dom:
                dominated_by.append(elite_id)
                bootstrap_cis[elite_id] = {k: v.to_dict() for k, v in elite_cis.items()}

        if dominated_by:
            return self._make_rejection_receipt(
                candidate,
                decision="REJECTED",
                violation_type="pareto_lcb_dominated",
                reasons=("pareto_lcb_dominated",),
                dominated_by=dominated_by,
                bootstrap_cis=bootstrap_cis,
                holdout_seal_verified=True,
                negative_ledger_cleared=True,
                evidence={"dominated_by": dominated_by},
            )

        for elite_id, elite in ordered_frontier:
            if elite_id == candidate.candidate_id:
                continue
            cand_dom, cand_cis = lcb_dominates(
                candidate,
                elite,
                budget=self.budget,
                n_resamples=self.n_resamples,
                alpha=self.alpha,
            )
            if cand_dom:
                evicted_elites.append(elite_id)
                bootstrap_cis[elite_id] = {k: v.to_dict() for k, v in cand_cis.items()}
                del self._frontier[elite_id]
                self._evicted_history.append((elite_id, candidate.candidate_id))

        self._frontier[candidate.candidate_id] = candidate
        return ParetoPromotionReceipt(
            candidate_id=candidate.candidate_id,
            family=candidate.family,
            promoted=True,
            decision="PROMOTED",
            reasons=("admitted_to_pareto_frontier",),
            dominated_by=(),
            evicted_elites=tuple(evicted_elites),
            bootstrap_cis=bootstrap_cis,
            holdout_seal_verified=True,
            negative_ledger_cleared=True,
            negative_ledger_entry_sha256=None,
            freeze_state=self._freeze_state.to_dict(),
        )

    def rank_frontier(self) -> list[CandidateEvaluation]:
        """Return frontier elites in deterministic order with reproducible tie-breaking.

        Orders elites by descending mean objectives (in sorted objective name
        order) and breaks ties deterministically by ``(candidate_id, family)``.
        """
        elites = list(self._frontier.values())
        if not elites:
            return []
        all_objectives = sorted(
            {obj for elite in elites for obj in elite.mean_objectives()}
        )

        def _sort_key(cand: CandidateEvaluation) -> tuple[Any, ...]:
            means = cand.mean_objectives()
            obj_scores = tuple(-means.get(obj, float("-inf")) for obj in all_objectives)
            return (*obj_scores, cand.candidate_id, cand.family)

        return sorted(elites, key=_sort_key)

    def verify_frontier_invariant(self) -> tuple[bool, list[tuple[str, str]]]:
        """Verify NO archived frontier elite is LCB-dominated by any other elite."""
        violations: list[tuple[str, str]] = []
        items = sorted(
            self._frontier.items(),
            key=lambda kv: (kv[1].candidate_id, kv[1].family),
        )
        for id_a, cand_a in items:
            for id_b, cand_b in items:
                if id_a == id_b:
                    continue
                dom, _ = lcb_dominates(
                    cand_a,
                    cand_b,
                    budget=self.budget,
                    n_resamples=self.n_resamples,
                    alpha=self.alpha,
                )
                if dom:
                    violations.append((id_a, id_b))
        return (len(violations) == 0), violations

    def evaluate_multi_seat_crucible(
        self,
        *,
        seat_count: int = 4,
        mode: str = "synthetic_test",
        stage_b_paused: bool = True,
    ) -> dict[str, Any]:
        """Run the multi-seat isolation & fairness crucible for arena candidates."""
        from fractalpus.arena_v2.multi_seat_crucible import run_crucible

        result = run_crucible(
            seat_count=seat_count,
            mode=mode,
            stage_b_paused=stage_b_paused,
        )
        return result.to_dict()
