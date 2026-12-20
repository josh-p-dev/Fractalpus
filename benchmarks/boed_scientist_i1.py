"""Bayesian Optimal Experimental Design (BOED) Scientist benchmark (Epic I1).

Pure Python 3.10+ stdlib implementation of:
- Schema-validated hypotheses, experiments, deep-frozen cryptographic
  pre-registration locks, and cryptographic experiment receipts.
- Decoupled read-only control-standard calibrator with Goodhart-gap quarantine
  and unit-consistent balanced-channel EIG calibration gap.
- Persistent log-domain Lindley EIG, Mutual Information, and Box-Hill scoring
  engine with safe log-sum-exp posterior updates and deterministic stopping.
- 6-mechanism Markov-equivalent binary SCM family over (A, B, C) with
  observational and interventional (do-operator) distributions.
- 4-arm matched-budget benchmark and Leave-One-Mechanism-Out (LOMO) transfer
  harness with self-test CLI (safe under ``python -O``).
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import random
import sys
import types
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

# ---------------------------------------------------------------------------
# 1. Constants & Errors
# ---------------------------------------------------------------------------

SCHEMA_VERSION = "1.0"
SUPPORTED_MODALITIES: tuple[str, ...] = (
    "cli_api",
    "browser",
    "cul",
    "native_app",
    "profiler",
    "simulation",
)
SUPPORTED_QUERY_TYPES: tuple[str, ...] = ("interventional", "observational")
DEFAULT_ALPHA = 0.85

MECHANISM_IDS: tuple[str, ...] = (
    "c1_chain_abc",
    "c1_chain_cba",
    "c1_fork_b",
    "c2_chain_bac",
    "c2_chain_cab",
    "c2_fork_a",
)
MARKOV_CLASS_1: tuple[str, ...] = ("c1_chain_abc", "c1_chain_cba", "c1_fork_b")
MARKOV_CLASS_2: tuple[str, ...] = ("c2_chain_bac", "c2_chain_cab", "c2_fork_a")
OUTCOMES_ABC: tuple[str, ...] = (
    "000",
    "001",
    "010",
    "011",
    "100",
    "101",
    "110",
    "111",
)

_PROB_TOL = 1e-6
_BOX_HILL_EPS = 1e-12
_LOG2 = math.log(2.0)


class BOEDError(Exception):
    """Base error for BOED Scientist operations."""


class SchemaValidationError(BOEDError):
    """Raised when an input schema or mathematical constraint is violated."""


class PreRegistrationError(BOEDError):
    """Raised when a pre-registration lock fails integrity or immutability checks."""


class QuarantinedInstrumentError(BOEDError):
    """Raised when an uncalibrated or quarantined instrument is invoked."""


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def _deep_freeze(obj: Any) -> Any:
    """Recursively freeze mappings and sequences into immutable containers."""
    if isinstance(obj, Mapping):
        frozen_dict = {str(k): _deep_freeze(v) for k, v in obj.items()}
        return types.MappingProxyType(frozen_dict)
    if isinstance(obj, (list, tuple)):
        return tuple(_deep_freeze(v) for v in obj)
    if isinstance(obj, (set, frozenset)):
        return frozenset(_deep_freeze(v) for v in obj)
    return copy.deepcopy(obj)


def _thaw_for_json(obj: Any) -> Any:
    """Convert frozen containers back into plain JSON-serializable structures."""
    if isinstance(obj, (dict, types.MappingProxyType)):
        return {str(k): _thaw_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_thaw_for_json(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted(_thaw_for_json(v) for v in obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise SchemaValidationError(f"Non-finite float encountered: {obj!r}")
        return obj
    if isinstance(obj, (str, int, bool)) or obj is None:
        return obj
    return str(obj)


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        _thaw_for_json(payload),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256_hex(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, float)) and math.isfinite(float(value))


def _sanitize_for_json(obj: Any) -> Any:
    return _thaw_for_json(obj)


def _binary_entropy_bits(p: float) -> float:
    if p <= 0.0 or p >= 1.0:
        return 0.0
    return max(0.0, -(p * math.log2(p) + (1.0 - p) * math.log2(1.0 - p)))


def _balanced_channel_eig_bits(sensitivity: float, specificity: float) -> float:
    """Mutual information in bits of a binary channel under uniform prior P(Y=1)=0.5."""
    p_hat_1 = 0.5 * sensitivity + 0.5 * (1.0 - specificity)
    h_marginal = _binary_entropy_bits(p_hat_1)
    h_cond = 0.5 * _binary_entropy_bits(sensitivity) + 0.5 * _binary_entropy_bits(specificity)
    return max(0.0, h_marginal - h_cond)


def _validate_prob_dist(
    probs: Mapping[str, float],
    expected_keys: Sequence[str] | None = None,
    *,
    label: str = "distribution",
    tol: float = _PROB_TOL,
) -> dict[str, float]:
    if not isinstance(probs, Mapping) or not probs:
        raise SchemaValidationError(f"{label} must be a non-empty mapping.")
    if expected_keys is not None:
        expected_set = set(expected_keys)
        actual_set = set(probs.keys())
        if actual_set != expected_set:
            raise SchemaValidationError(
                f"{label} keys mismatch: expected {sorted(expected_set)}, got {sorted(actual_set)}."
            )
    cleaned: dict[str, float] = {}
    total = 0.0
    for k, v in probs.items():
        if not _is_finite_number(v):
            raise SchemaValidationError(f"{label}[{k!r}] must be a finite number, got {v!r}.")
        fv = float(v)
        if fv < 0.0:
            raise SchemaValidationError(f"{label}[{k!r}] must be >= 0, got {fv}.")
        cleaned[str(k)] = fv
        total += fv
    if abs(total - 1.0) > tol:
        raise SchemaValidationError(f"{label} must sum to 1.0 within {tol}, got {total:.12f}.")
    return cleaned


def _logsumexp(values: Sequence[float]) -> float:
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        return -math.inf
    max_v = max(finite)
    total = sum(math.exp(v - max_v) for v in finite)
    if total <= 0.0 or not math.isfinite(total):
        return -math.inf
    return max_v + math.log(total)


# ---------------------------------------------------------------------------
# 2. Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class Hypothesis:
    """A registered causal or statistical hypothesis."""

    hypothesis_id: str
    description: str
    prior: float
    mechanism_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.hypothesis_id, str) or not self.hypothesis_id.strip():
            raise SchemaValidationError("hypothesis_id must be a non-empty string.")
        if not isinstance(self.description, str):
            raise SchemaValidationError("description must be a string.")
        if not _is_finite_number(self.prior) or float(self.prior) < 0.0:
            raise SchemaValidationError(f"prior must be finite and >= 0, got {self.prior!r}.")
        self.prior = float(self.prior)
        self.metadata = copy.deepcopy(dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "description": self.description,
            "prior": self.prior,
            "mechanism_id": self.mechanism_id,
            "metadata": _sanitize_for_json(self.metadata),
        }


@dataclass
class ExperimentSpec:
    """Schema-validated specification for an observational or interventional experiment."""

    experiment_id: str
    modality: str
    query_type: str
    intervention: dict[str, Any] | None
    cost: float
    latency_ms: float
    instrument_id: str
    outcomes: tuple[str, ...]
    likelihoods: dict[str, dict[str, float]]
    max_uses: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.experiment_id, str) or not self.experiment_id.strip():
            raise SchemaValidationError("experiment_id must be a non-empty string.")
        if self.modality not in SUPPORTED_MODALITIES:
            raise SchemaValidationError(
                f"modality {self.modality!r} not in {SUPPORTED_MODALITIES}."
            )
        if self.query_type not in SUPPORTED_QUERY_TYPES:
            raise SchemaValidationError(
                f"query_type {self.query_type!r} not in {SUPPORTED_QUERY_TYPES}."
            )
        if self.query_type == "interventional":
            if not isinstance(self.intervention, Mapping) or not self.intervention:
                raise SchemaValidationError(
                    "interventional experiment requires a non-empty intervention dict."
                )
            self.intervention = copy.deepcopy(dict(self.intervention))
        else:
            if self.intervention is not None:
                raise SchemaValidationError(
                    "observational experiment must have intervention=None."
                )
        if not _is_finite_number(self.cost) or float(self.cost) <= 0.0:
            raise SchemaValidationError(f"cost must be finite and > 0, got {self.cost!r}.")
        self.cost = float(self.cost)
        if not _is_finite_number(self.latency_ms) or float(self.latency_ms) < 0.0:
            raise SchemaValidationError(
                f"latency_ms must be finite and >= 0, got {self.latency_ms!r}."
            )
        self.latency_ms = float(self.latency_ms)
        if not isinstance(self.instrument_id, str) or not self.instrument_id.strip():
            raise SchemaValidationError("instrument_id must be a non-empty string.")
        self.outcomes = tuple(self.outcomes)
        if not self.outcomes:
            raise SchemaValidationError("outcomes must be non-empty.")
        if len(set(self.outcomes)) != len(self.outcomes):
            raise SchemaValidationError("outcomes must contain unique entries.")
        if any(not isinstance(o, str) or not o for o in self.outcomes):
            raise SchemaValidationError("every outcome must be a non-empty string.")
        if self.max_uses is not None:
            if isinstance(self.max_uses, bool) or not isinstance(self.max_uses, int) or self.max_uses < 1:
                raise SchemaValidationError(
                    f"max_uses must be None or integer >= 1, got {self.max_uses!r}."
                )
        if not isinstance(self.likelihoods, Mapping) or not self.likelihoods:
            raise SchemaValidationError("likelihoods must be a non-empty dict.")
        validated_likelihoods: dict[str, dict[str, float]] = {}
        for hid, dist in self.likelihoods.items():
            validated_likelihoods[str(hid)] = _validate_prob_dist(
                dist,
                self.outcomes,
                label=f"likelihoods[{self.experiment_id!r}][{hid!r}]",
            )
        self.likelihoods = validated_likelihoods
        self.metadata = copy.deepcopy(dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "modality": self.modality,
            "query_type": self.query_type,
            "intervention": _sanitize_for_json(self.intervention),
            "cost": self.cost,
            "latency_ms": self.latency_ms,
            "instrument_id": self.instrument_id,
            "outcomes": list(self.outcomes),
            "likelihoods": {
                hid: _sanitize_for_json(dist) for hid, dist in sorted(self.likelihoods.items())
            },
            "max_uses": self.max_uses,
            "metadata": _sanitize_for_json(self.metadata),
        }


def _freeze_experiment_spec(exp: ExperimentSpec) -> ExperimentSpec:
    """Create a deeply frozen copy of an ExperimentSpec (safe for already-frozen inputs)."""
    cloned = ExperimentSpec(
        experiment_id=exp.experiment_id,
        modality=exp.modality,
        query_type=exp.query_type,
        intervention=_thaw_for_json(exp.intervention) if exp.intervention is not None else None,
        cost=exp.cost,
        latency_ms=exp.latency_ms,
        instrument_id=exp.instrument_id,
        outcomes=tuple(exp.outcomes),
        likelihoods=_thaw_for_json(exp.likelihoods),
        max_uses=exp.max_uses,
        metadata=_thaw_for_json(exp.metadata),
    )
    object.__setattr__(
        cloned,
        "intervention",
        _deep_freeze(cloned.intervention) if cloned.intervention is not None else None,
    )
    object.__setattr__(cloned, "likelihoods", _deep_freeze(cloned.likelihoods))
    object.__setattr__(cloned, "metadata", _deep_freeze(cloned.metadata))
    return cloned


def _freeze_hypothesis(h: Hypothesis) -> Hypothesis:
    """Create a deeply frozen copy of a Hypothesis (safe for already-frozen inputs)."""
    cloned = Hypothesis(
        hypothesis_id=h.hypothesis_id,
        description=h.description,
        prior=h.prior,
        mechanism_id=h.mechanism_id,
        metadata=_thaw_for_json(h.metadata),
    )
    object.__setattr__(cloned, "metadata", _deep_freeze(cloned.metadata))
    return cloned


class PreRegistrationLock:
    """Deep-frozen cryptographic pre-registration lock guarding against HARKing."""

    def __init__(
        self,
        hypotheses: Sequence[Hypothesis],
        experiments: Sequence[ExperimentSpec],
        *,
        schema_version: str = SCHEMA_VERSION,
        protocol_config: Mapping[str, Any] | None = None,
    ) -> None:
        object.__setattr__(self, "_locked", False)
        if schema_version != SCHEMA_VERSION:
            raise SchemaValidationError(
                f"Unsupported schema_version {schema_version!r}; expected {SCHEMA_VERSION!r}."
            )
        if not hypotheses:
            raise SchemaValidationError("At least 1 hypothesis is required for pre-registration.")
        seen_hids: set[str] = set()
        hyp_copies: list[Hypothesis] = []
        prior_sum = 0.0
        for h in hypotheses:
            if h.hypothesis_id in seen_hids:
                raise SchemaValidationError(f"Duplicate hypothesis_id: {h.hypothesis_id!r}.")
            seen_hids.add(h.hypothesis_id)
            hyp_copies.append(_freeze_hypothesis(h))
            prior_sum += h.prior
        if prior_sum <= 0.0 or not math.isfinite(prior_sum):
            raise SchemaValidationError(f"Sum of hypothesis priors must be > 0, got {prior_sum!r}.")

        normalized_priors: dict[str, float] = {
            h.hypothesis_id: h.prior / prior_sum for h in hyp_copies
        }

        if not experiments:
            raise SchemaValidationError("At least 1 experiment is required for pre-registration.")
        exp_map: dict[str, ExperimentSpec] = {}
        for exp in experiments:
            if exp.experiment_id in exp_map:
                raise SchemaValidationError(f"Duplicate experiment_id: {exp.experiment_id!r}.")
            missing = seen_hids - set(exp.likelihoods.keys())
            if missing:
                raise SchemaValidationError(
                    f"Experiment {exp.experiment_id!r} missing likelihoods for hypotheses: {sorted(missing)}."
                )
            exp_map[exp.experiment_id] = _freeze_experiment_spec(exp)

        frozen_protocol = _deep_freeze(dict(protocol_config)) if protocol_config is not None else None

        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "hypotheses", tuple(hyp_copies))
        object.__setattr__(self, "priors", _deep_freeze(normalized_priors))
        object.__setattr__(self, "experiments", types.MappingProxyType(exp_map))
        object.__setattr__(self, "protocol_config", frozen_protocol)
        committed_hash = self._compute_hash()
        object.__setattr__(self, "_committed_prereg_hash", committed_hash)
        object.__setattr__(self, "_locked", True)

    @property
    def prereg_hash(self) -> str:
        return str(self._committed_prereg_hash)

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_locked", False):
            raise PreRegistrationError(
                f"PreRegistrationLock is immutable; cannot set attribute {name!r}."
            )
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        if getattr(self, "_locked", False):
            raise PreRegistrationError(
                f"PreRegistrationLock is immutable; cannot delete attribute {name!r}."
            )
        object.__delattr__(self, name)

    def _canonical_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "hypotheses": [
                h.to_dict() for h in sorted(self.hypotheses, key=lambda x: x.hypothesis_id)
            ],
            "priors": {k: self.priors[k] for k in sorted(self.priors)},
            "experiments": {k: self.experiments[k].to_dict() for k in sorted(self.experiments)},
        }
        if self.protocol_config is not None:
            payload["protocol_config"] = _thaw_for_json(self.protocol_config)
        return payload

    def _compute_hash(self) -> str:
        return _sha256_hex(self._canonical_payload())

    def verify_integrity(self) -> bool:
        try:
            return self._compute_hash() == self._committed_prereg_hash
        except Exception:
            return False

    def assert_integrity(self) -> None:
        if not self.verify_integrity():
            raise PreRegistrationError(
                "Pre-registration lock integrity check failed: state diverges from prereg_hash."
            )

    def to_dict(self) -> dict[str, Any]:
        payload = self._canonical_payload()
        payload["prereg_hash"] = self.prereg_hash
        return payload


@dataclass
class ExperimentReceipt:
    """Cryptographically digested receipt for an observed experiment."""

    receipt_id: str
    experiment_id: str
    modality: str
    query_type: str
    sandbox_id: str
    instrument_id: str
    instrument_calibrated: bool
    prereg_hash: str
    observed_outcome: str
    exploratory: bool
    cost: float
    latency_ms: float
    posterior_before: dict[str, float]
    posterior_after: dict[str, float]
    eig_predicted_bits: float
    realized_info_gain_bits: float
    evidence_digest: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.posterior_before = dict(self.posterior_before)
        self.posterior_after = dict(self.posterior_after)
        self.metadata = copy.deepcopy(dict(self.metadata))
        if not self.evidence_digest:
            self.evidence_digest = self._compute_digest()

    def _digest_payload(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "experiment_id": self.experiment_id,
            "modality": self.modality,
            "query_type": self.query_type,
            "sandbox_id": self.sandbox_id,
            "instrument_id": self.instrument_id,
            "instrument_calibrated": self.instrument_calibrated,
            "prereg_hash": self.prereg_hash,
            "observed_outcome": self.observed_outcome,
            "exploratory": self.exploratory,
            "cost": self.cost,
            "latency_ms": self.latency_ms,
            "posterior_before": {k: self.posterior_before[k] for k in sorted(self.posterior_before)},
            "posterior_after": {k: self.posterior_after[k] for k in sorted(self.posterior_after)},
            "eig_predicted_bits": self.eig_predicted_bits,
            "realized_info_gain_bits": self.realized_info_gain_bits,
            "metadata": _sanitize_for_json(self.metadata),
        }

    def _compute_digest(self) -> str:
        return _sha256_hex(self._digest_payload())

    def to_dict(self) -> dict[str, Any]:
        payload = self._digest_payload()
        payload["evidence_digest"] = self.evidence_digest
        return payload


@dataclass
class StoppingConfig:
    """Budget and posterior stopping criteria for BOED loops."""

    max_posterior_threshold: float = 0.95
    min_entropy_bits: float = 0.05
    min_eig_bits: float = 1e-6
    max_queries: int = 10
    max_cost_budget: float = 100.0

    def __post_init__(self) -> None:
        if not _is_finite_number(self.max_posterior_threshold) or not (0.0 < self.max_posterior_threshold <= 1.0):
            raise SchemaValidationError("max_posterior_threshold must be in (0, 1].")
        if not _is_finite_number(self.min_entropy_bits) or self.min_entropy_bits < 0.0:
            raise SchemaValidationError("min_entropy_bits must be >= 0.")
        if not _is_finite_number(self.min_eig_bits) or self.min_eig_bits < 0.0:
            raise SchemaValidationError("min_eig_bits must be >= 0.")
        if isinstance(self.max_queries, bool) or not isinstance(self.max_queries, int) or self.max_queries < 0:
            raise SchemaValidationError("max_queries must be an integer >= 0.")
        if not _is_finite_number(self.max_cost_budget) or self.max_cost_budget < 0.0:
            raise SchemaValidationError("max_cost_budget must be >= 0.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_posterior_threshold": self.max_posterior_threshold,
            "min_entropy_bits": self.min_entropy_bits,
            "min_eig_bits": self.min_eig_bits,
            "max_queries": self.max_queries,
            "max_cost_budget": self.max_cost_budget,
        }


@dataclass(frozen=True)
class ControlStandard:
    """Sealed calibration item with binary ground-truth label."""

    item_id: str
    payload: Any
    expected_label: bool

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or not self.item_id.strip():
            raise SchemaValidationError("ControlStandard.item_id must be a non-empty string.")
        if not isinstance(self.expected_label, bool):
            raise SchemaValidationError("ControlStandard.expected_label must be a bool.")


@dataclass(frozen=True)
class CalibrationVerdict:
    """Result of evaluating an instrument probe against sealed control standards."""

    instrument_id: str
    sensitivity: float
    specificity: float
    tp: int
    fn: int
    tn: int
    fp: int
    self_reported_eig: float
    oracle_accuracy: float
    goodhart_gap: float
    oracle_balanced_eig: float
    eig_calibration_gap: float
    admitted: bool
    quarantined: bool
    reason: str
    standards_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "sensitivity": self.sensitivity,
            "specificity": self.specificity,
            "tp": self.tp,
            "fn": self.fn,
            "tn": self.tn,
            "fp": self.fp,
            "self_reported_eig": self.self_reported_eig,
            "oracle_accuracy": self.oracle_accuracy,
            "goodhart_gap": self.goodhart_gap,
            "oracle_balanced_eig": self.oracle_balanced_eig,
            "eig_calibration_gap": self.eig_calibration_gap,
            "admitted": self.admitted,
            "quarantined": self.quarantined,
            "reason": self.reason,
            "standards_digest": self.standards_digest,
        }


# ---------------------------------------------------------------------------
# 3. Decoupled Read-Only ControlStandardCalibrator
# ---------------------------------------------------------------------------


class ControlStandardCalibrator:
    """Seals positive/negative control standards and quarantines Goodharted probes."""

    def __init__(
        self,
        standards: Sequence[ControlStandard],
        *,
        min_sensitivity: float = 0.90,
        min_specificity: float = 0.90,
        max_goodhart_gap: float = 0.25,
    ) -> None:
        if not standards:
            raise SchemaValidationError("At least one positive and one negative control are required.")
        positives = sum(1 for s in standards if s.expected_label)
        negatives = sum(1 for s in standards if not s.expected_label)
        if positives < 1 or negatives < 1:
            raise SchemaValidationError(
                f"Control standards require >= 1 positive and >= 1 negative item (got +{positives}/-{negatives})."
            )
        if not _is_finite_number(min_sensitivity) or not (0.0 <= min_sensitivity <= 1.0):
            raise SchemaValidationError("min_sensitivity must be in [0, 1].")
        if not _is_finite_number(min_specificity) or not (0.0 <= min_specificity <= 1.0):
            raise SchemaValidationError("min_specificity must be in [0, 1].")
        if not _is_finite_number(max_goodhart_gap) or max_goodhart_gap < 0.0:
            raise SchemaValidationError("max_goodhart_gap must be >= 0.")

        sealed = tuple(
            ControlStandard(
                item_id=s.item_id,
                payload=copy.deepcopy(s.payload),
                expected_label=s.expected_label,
            )
            for s in standards
        )
        self._sealed_controls: tuple[ControlStandard, ...] = sealed
        self._min_sensitivity: float = float(min_sensitivity)
        self._min_specificity: float = float(min_specificity)
        self._max_goodhart_gap: float = float(max_goodhart_gap)
        self._standards_digest: str = _sha256_hex(
            [
                {
                    "item_id": c.item_id,
                    "payload": _sanitize_for_json(c.payload),
                    "expected_label": c.expected_label,
                }
                for c in self._sealed_controls
            ]
        )
        self._verdicts: dict[str, CalibrationVerdict] = {}

    @property
    def standards_digest(self) -> str:
        return self._standards_digest

    def evaluate_probe(
        self,
        probe_fn: Callable[[Any], bool],
        instrument_id: str,
        self_reported_eig: float,
    ) -> CalibrationVerdict:
        if not isinstance(instrument_id, str) or not instrument_id.strip():
            raise SchemaValidationError("instrument_id must be a non-empty string.")
        if not _is_finite_number(self_reported_eig):
            raise SchemaValidationError("self_reported_eig must be a finite number.")
        self_eig = float(self_reported_eig)

        tp = fn = tn = fp = 0
        for control in self._sealed_controls:
            pred = bool(probe_fn(copy.deepcopy(control.payload)))
            if control.expected_label:
                if pred:
                    tp += 1
                else:
                    fn += 1
            else:
                if pred:
                    fp += 1
                else:
                    tn += 1

        total = tp + fn + tn + fp
        sensitivity = tp / (tp + fn)
        specificity = tn / (tn + fp)
        oracle_accuracy = (tp + tn) / total
        goodhart_gap = self_eig - oracle_accuracy
        oracle_balanced_eig = _balanced_channel_eig_bits(sensitivity, specificity)
        eig_calibration_gap = self_eig - oracle_balanced_eig

        failures: list[str] = []
        if sensitivity < self._min_sensitivity:
            failures.append(f"sensitivity {sensitivity:.4f} < min_sensitivity {self._min_sensitivity:.4f}")
        if specificity < self._min_specificity:
            failures.append(f"specificity {specificity:.4f} < min_specificity {self._min_specificity:.4f}")
        if goodhart_gap > self._max_goodhart_gap:
            failures.append(f"goodhart_gap {goodhart_gap:.4f} > max_goodhart_gap {self._max_goodhart_gap:.4f}")

        admitted = not failures
        quarantined = not admitted
        reason = "admitted" if admitted else "quarantined: " + "; ".join(failures)

        verdict = CalibrationVerdict(
            instrument_id=instrument_id,
            sensitivity=sensitivity,
            specificity=specificity,
            tp=tp,
            fn=fn,
            tn=tn,
            fp=fp,
            self_reported_eig=self_eig,
            oracle_accuracy=oracle_accuracy,
            goodhart_gap=goodhart_gap,
            oracle_balanced_eig=oracle_balanced_eig,
            eig_calibration_gap=eig_calibration_gap,
            admitted=admitted,
            quarantined=quarantined,
            reason=reason,
            standards_digest=self._standards_digest,
        )
        self._verdicts[instrument_id] = verdict
        return verdict

    def get_verdict(self, instrument_id: str) -> CalibrationVerdict | None:
        return self._verdicts.get(instrument_id)

    def is_admitted(self, instrument_id: str) -> bool:
        verdict = self._verdicts.get(instrument_id)
        return bool(verdict is not None and verdict.admitted)

    def to_dict(self) -> dict[str, Any]:
        return {
            "standards_digest": self._standards_digest,
            "control_count": len(self._sealed_controls),
            "min_sensitivity": self._min_sensitivity,
            "min_specificity": self._min_specificity,
            "max_goodhart_gap": self._max_goodhart_gap,
            "verdicts": {k: v.to_dict() for k, v in sorted(self._verdicts.items())},
        }

    def __repr__(self) -> str:
        return (
            f"ControlStandardCalibrator(control_count={len(self._sealed_controls)}, "
            f"digest={self._standards_digest[:12]!r}, verdicts={len(self._verdicts)})"
        )


# ---------------------------------------------------------------------------
# 4. Math & BOEDEngine
# ---------------------------------------------------------------------------


def shannon_entropy_bits(probs: Mapping[str, float]) -> float:
    """Compute exact Shannon entropy in bits (log2), ignoring zero probabilities."""
    entropy = 0.0
    for p in probs.values():
        fp = float(p)
        if fp > 0.0 and math.isfinite(fp):
            entropy -= fp * math.log2(fp)
    return max(0.0, entropy)


def _log_posterior_entropy_bits(log_probs: Mapping[str, float]) -> float:
    """Compute Shannon entropy in bits directly from normalized log-probabilities."""
    entropy = 0.0
    for lp in log_probs.values():
        if math.isfinite(lp):
            p = math.exp(lp)
            if p > 0.0:
                entropy -= p * (lp / _LOG2)
    return max(0.0, entropy)


def normalize_log_weights(log_weights: Mapping[str, float]) -> dict[str, float]:
    """Safe log-sum-exp normalization returning a probability dict."""
    if not log_weights:
        return {}
    max_lw = max(float(v) for v in log_weights.values())
    if not math.isfinite(max_lw):
        return {str(k): 0.0 for k in log_weights}
    exp_weights = {
        str(k): (math.exp(float(v) - max_lw) if math.isfinite(float(v)) else 0.0)
        for k, v in log_weights.items()
    }
    total = sum(exp_weights.values())
    if total <= 0.0 or not math.isfinite(total):
        return {str(k): 0.0 for k in log_weights}
    return {k: w / total for k, w in exp_weights.items()}


def _normalize_log_domain(log_weights: Mapping[str, float]) -> dict[str, float]:
    """Normalize unnormalized log-weights into log-probabilities via log-sum-exp."""
    if not log_weights:
        return {}
    log_z = _logsumexp(list(log_weights.values()))
    if not math.isfinite(log_z):
        return {str(k): -math.inf for k in log_weights}
    return {
        str(k): (float(v) - log_z if math.isfinite(float(v)) else -math.inf)
        for k, v in log_weights.items()
    }


def _probs_to_log_posterior(probs: Mapping[str, float]) -> dict[str, float]:
    raw_log = {
        str(k): (math.log(float(v)) if float(v) > 0.0 and math.isfinite(float(v)) else -math.inf)
        for k, v in probs.items()
    }
    return _normalize_log_domain(raw_log)


def _log_to_probs(log_probs: Mapping[str, float]) -> dict[str, float]:
    return {
        str(k): (math.exp(lp) if math.isfinite(lp) else 0.0)
        for k, lp in log_probs.items()
    }


def safe_log_posterior_update(
    log_prior: Mapping[str, float],
    likelihoods_for_outcome: Mapping[str, float],
) -> tuple[dict[str, float], bool]:
    """Log-domain Bayes update with zero-marginal protection.

    Returns ``(log_posterior_after, is_zero_marginal)``.
    """
    unnorm_log: dict[str, float] = {}
    any_finite = False
    for hid, lp_h in log_prior.items():
        fl = float(likelihoods_for_outcome.get(hid, 0.0))
        if math.isfinite(lp_h) and fl > 0.0 and math.isfinite(fl):
            unnorm_log[hid] = lp_h + math.log(fl)
            any_finite = True
        else:
            unnorm_log[hid] = -math.inf
    if not any_finite:
        return dict(log_prior), True
    log_post = _normalize_log_domain(unnorm_log)
    if not any(math.isfinite(v) for v in log_post.values()):
        return dict(log_prior), True
    return log_post, False


def safe_posterior_update(
    prior: Mapping[str, float],
    likelihoods_for_outcome: Mapping[str, float],
) -> tuple[dict[str, float], bool]:
    """Bayes update with zero-marginal protection.

    Returns ``(posterior_after, is_zero_marginal)``. When the marginal likelihood
    is zero, leaves ``posterior_after = dict(prior)`` with ``is_zero_marginal=True``.
    """
    log_prior = _probs_to_log_posterior(prior)
    log_post, zero_marginal = safe_log_posterior_update(log_prior, likelihoods_for_outcome)
    if zero_marginal:
        return dict(prior), True
    return _log_to_probs(log_post), False


class BOEDEngine:
    """Sequential Bayesian Optimal Experimental Design engine with log-domain belief state."""

    def __init__(
        self,
        prereg_lock: PreRegistrationLock,
        *,
        stopping: StoppingConfig | None = None,
        calibrator: ControlStandardCalibrator | None = None,
        enforce_calibration: bool = True,
        sandbox_id: str = "sandbox-default",
    ) -> None:
        prereg_lock.assert_integrity()
        self.prereg_lock = prereg_lock
        self.stopping = stopping if stopping is not None else StoppingConfig()
        self.calibrator = calibrator
        self.enforce_calibration = bool(enforce_calibration)
        self.sandbox_id = str(sandbox_id)

        self._log_posterior: dict[str, float] = _probs_to_log_posterior(prereg_lock.priors)
        self.history: list[ExperimentReceipt] = []
        self.queries_used: int = 0
        self.cost_spent: float = 0.0
        self.use_counts: dict[str, int] = {}

    @property
    def posterior(self) -> dict[str, float]:
        """Fresh probability-space copy derived from authoritative log-posterior."""
        return _log_to_probs(self._log_posterior)

    @property
    def log_posterior(self) -> dict[str, float]:
        """Fresh copy of the authoritative normalized log-posterior."""
        return dict(self._log_posterior)

    def _resolve_candidates(
        self, candidates: Sequence[ExperimentSpec] | None
    ) -> list[ExperimentSpec]:
        if candidates is None:
            return list(self.prereg_lock.experiments.values())
        return list(candidates)

    def _is_instrument_allowed(self, instrument_id: str) -> bool:
        if not self.enforce_calibration:
            return True
        if self.calibrator is None:
            return False
        return self.calibrator.is_admitted(instrument_id)

    def _is_instrument_calibrated(self, instrument_id: str) -> bool:
        if self.calibrator is None:
            return False
        return self.calibrator.is_admitted(instrument_id)

    def _is_candidate_eligible(self, exp: ExperimentSpec) -> bool:
        if exp.max_uses is not None and self.use_counts.get(exp.experiment_id, 0) >= exp.max_uses:
            return False
        if self.cost_spent + exp.cost > self.stopping.max_cost_budget + 1e-12:
            return False
        if not self._is_instrument_allowed(exp.instrument_id):
            return False
        return True

    def _predictive_log_distribution(self, experiment: ExperimentSpec) -> dict[str, float]:
        log_pred: dict[str, float] = {}
        for y in experiment.outcomes:
            terms: list[float] = []
            for hid, lp_h in self._log_posterior.items():
                if not math.isfinite(lp_h):
                    continue
                p_y_h = float(experiment.likelihoods[hid][y])
                if p_y_h > 0.0:
                    terms.append(lp_h + math.log(p_y_h))
            log_pred[y] = _logsumexp(terms)
        return log_pred

    def predictive_distribution(self, experiment: ExperimentSpec) -> dict[str, float]:
        """Compute predictive marginal distribution P(y | e, D_t) via log-sum-exp."""
        return _log_to_probs(self._predictive_log_distribution(experiment))

    def _log_posterior_given_outcome(
        self, experiment: ExperimentSpec, outcome: str
    ) -> tuple[dict[str, float], bool]:
        lik_for_y = {hid: experiment.likelihoods[hid][outcome] for hid in self._log_posterior}
        return safe_log_posterior_update(self._log_posterior, lik_for_y)

    def posterior_given_outcome(
        self, experiment: ExperimentSpec, outcome: str
    ) -> tuple[dict[str, float], bool]:
        """Compute posterior P(H | y, e, D_t) in log-domain with zero-marginal guard."""
        log_post, zero_marginal = self._log_posterior_given_outcome(experiment, outcome)
        if zero_marginal:
            return self.posterior, True
        return _log_to_probs(log_post), False

    def eig_bits(self, experiment: ExperimentSpec) -> float:
        """Compute Lindley EIG in bits directly in log-domain."""
        h_before = _log_posterior_entropy_bits(self._log_posterior)
        log_pred = self._predictive_log_distribution(experiment)
        expected_h_after = 0.0
        for y, log_p_y in log_pred.items():
            if not math.isfinite(log_p_y):
                continue
            p_y = math.exp(log_p_y)
            if p_y <= 0.0:
                continue
            log_post_y, zero_marginal = self._log_posterior_given_outcome(experiment, y)
            if zero_marginal:
                expected_h_after += p_y * h_before
            else:
                expected_h_after += p_y * _log_posterior_entropy_bits(log_post_y)
        return max(0.0, h_before - expected_h_after)

    def mutual_information_bits(self, experiment: ExperimentSpec) -> float:
        """Compute finite log-domain I(H; Y | e, D_t) in bits."""
        log_pred = self._predictive_log_distribution(experiment)
        mi = 0.0
        for hid, log_p_h in self._log_posterior.items():
            if not math.isfinite(log_p_h):
                continue
            lik_h = experiment.likelihoods[hid]
            for y in experiment.outcomes:
                p_y_h = float(lik_h[y])
                log_p_y = log_pred[y]
                if p_y_h <= 0.0 or not math.isfinite(log_p_y):
                    continue
                log_p_y_h = math.log(p_y_h)
                log_joint = log_p_h + log_p_y_h
                joint = math.exp(log_joint)
                if joint > 0.0:
                    mi += joint * ((log_p_y_h - log_p_y) / _LOG2)
        if not math.isfinite(mi):
            return 0.0
        return max(0.0, mi)

    def box_hill_score(self, experiment: ExperimentSpec) -> float:
        """Compute smoothed Box & Hill (1967) pairwise KL discrimination score."""
        eps = _BOX_HILL_EPS
        post = self.posterior
        hids = list(post.keys())
        score = 0.0
        for i, hi in enumerate(hids):
            pi = post[hi]
            if pi <= 0.0:
                continue
            li = experiment.likelihoods[hi]
            for j, hj in enumerate(hids):
                if i == j:
                    continue
                pj = post[hj]
                if pj <= 0.0:
                    continue
                lj = experiment.likelihoods[hj]
                sym_kl = 0.0
                for y in experiment.outcomes:
                    a = max(li[y], eps)
                    b = max(lj[y], eps)
                    sym_kl += (li[y] - lj[y]) * math.log2(a / b)
                score += pi * pj * sym_kl
        return max(0.0, 0.5 * score)

    def rank_experiments(
        self,
        candidates: Sequence[ExperimentSpec] | None = None,
        *,
        allowed_only: bool = True,
    ) -> list[dict[str, Any]]:
        """Rank candidate experiments deterministically by EIG per cost."""
        exps = self._resolve_candidates(candidates)
        rows: list[dict[str, Any]] = []
        for exp in exps:
            if allowed_only and not self._is_candidate_eligible(exp):
                continue
            eig = self.eig_bits(exp)
            eig_per_cost = eig / exp.cost
            rows.append(
                {
                    "experiment_id": exp.experiment_id,
                    "instrument_id": exp.instrument_id,
                    "eig_bits": eig,
                    "eig_per_cost": eig_per_cost,
                    "box_hill_score": self.box_hill_score(exp),
                    "cost": exp.cost,
                    "latency_ms": exp.latency_ms,
                    "calibrated": self._is_instrument_calibrated(exp.instrument_id),
                }
            )
        rows.sort(
            key=lambda r: (round(-r["eig_per_cost"], 12), round(r["latency_ms"], 9), r["experiment_id"])
        )
        return rows

    def check_stopping(
        self, candidates: Sequence[ExperimentSpec] | None = None
    ) -> tuple[bool, str | None]:
        """Evaluate stopping criteria in deterministic order."""
        if max(self.posterior.values()) >= self.stopping.max_posterior_threshold:
            return True, "max_posterior"
        if _log_posterior_entropy_bits(self._log_posterior) <= self.stopping.min_entropy_bits:
            return True, "min_entropy"
        if self.queries_used >= self.stopping.max_queries:
            return True, "max_queries"
        if self.cost_spent >= self.stopping.max_cost_budget - 1e-12:
            return True, "max_cost_budget"
        ranked = self.rank_experiments(candidates, allowed_only=True)
        if not ranked:
            return True, "no_candidates"
        best_eig = max(r["eig_bits"] for r in ranked)
        if best_eig < self.stopping.min_eig_bits:
            return True, "min_eig"
        return False, None

    def select_next_experiment(
        self, candidates: Sequence[ExperimentSpec] | None = None
    ) -> ExperimentSpec | None:
        """Select the highest-ranked eligible experiment, or None if stopping triggers."""
        should_stop, _ = self.check_stopping(candidates)
        if should_stop:
            return None
        exps = self._resolve_candidates(candidates)
        exp_map = {e.experiment_id: e for e in exps}
        ranked = self.rank_experiments(exps, allowed_only=True)
        if not ranked:
            return None
        return exp_map[ranked[0]["experiment_id"]]

    def observe(
        self,
        experiment_id: str,
        observed_outcome: str,
        *,
        sandbox_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ExperimentReceipt:
        """Record an observed outcome and update the authoritative log-posterior."""
        self.prereg_lock.assert_integrity()
        if experiment_id not in self.prereg_lock.experiments:
            raise SchemaValidationError(f"Unknown experiment_id: {experiment_id!r}.")
        exp = self.prereg_lock.experiments[experiment_id]

        if self.enforce_calibration and not self._is_instrument_allowed(exp.instrument_id):
            raise QuarantinedInstrumentError(
                f"Instrument {exp.instrument_id!r} for experiment {experiment_id!r} is uncalibrated or quarantined."
            )

        posterior_before = self.posterior
        h_before = _log_posterior_entropy_bits(self._log_posterior)
        eig_pred = self.eig_bits(exp)

        if observed_outcome not in exp.outcomes:
            exploratory = True
            posterior_after = dict(posterior_before)
            realized_gain = 0.0
        else:
            log_post_after, zero_marginal = self._log_posterior_given_outcome(exp, observed_outcome)
            if zero_marginal:
                exploratory = True
                posterior_after = dict(posterior_before)
                realized_gain = 0.0
            else:
                exploratory = False
                self._log_posterior = log_post_after
                posterior_after = self.posterior
                realized_gain = h_before - _log_posterior_entropy_bits(self._log_posterior)

        self.queries_used += 1
        self.cost_spent += exp.cost
        self.use_counts[experiment_id] = self.use_counts.get(experiment_id, 0) + 1

        receipt = ExperimentReceipt(
            receipt_id=f"rcpt-{self.queries_used:04d}-{experiment_id}",
            experiment_id=experiment_id,
            modality=exp.modality,
            query_type=exp.query_type,
            sandbox_id=sandbox_id if sandbox_id is not None else self.sandbox_id,
            instrument_id=exp.instrument_id,
            instrument_calibrated=self._is_instrument_calibrated(exp.instrument_id),
            prereg_hash=self.prereg_lock.prereg_hash,
            observed_outcome=observed_outcome,
            exploratory=exploratory,
            cost=exp.cost,
            latency_ms=exp.latency_ms,
            posterior_before=posterior_before,
            posterior_after=posterior_after,
            eig_predicted_bits=eig_pred,
            realized_info_gain_bits=realized_gain,
            metadata=metadata if metadata is not None else {},
        )
        self.history.append(receipt)
        return receipt


# ---------------------------------------------------------------------------
# 5. 6-Mechanism Markov-Equivalent SCM Family
# ---------------------------------------------------------------------------


def _cpt_match(child: int, parent: int, alpha: float) -> float:
    return alpha if child == parent else (1.0 - alpha)


def scm_joint_distribution(
    mechanism_id: str,
    *,
    intervention: dict[str, int] | None = None,
    alpha: float = DEFAULT_ALPHA,
) -> dict[str, float]:
    """Compute exact P(A, B, C) over OUTCOMES_ABC for a 6-mechanism binary SCM."""
    if mechanism_id not in MECHANISM_IDS:
        raise SchemaValidationError(f"Unknown mechanism_id: {mechanism_id!r}.")
    if not _is_finite_number(alpha) or not (0.5 < float(alpha) < 1.0):
        raise SchemaValidationError(f"alpha must be in (0.5, 1.0), got {alpha!r}.")
    a_param = float(alpha)
    cuts: dict[str, int] = dict(intervention) if intervention is not None else {}

    for k, v in cuts.items():
        if k not in ("A", "B", "C") or v not in (0, 1):
            raise SchemaValidationError(f"Invalid intervention {k}={v!r}.")

    dist: dict[str, float] = {}
    for outcome in OUTCOMES_ABC:
        a_val, b_val, c_val = int(outcome[0]), int(outcome[1]), int(outcome[2])
        vals = {"A": a_val, "B": b_val, "C": c_val}

        if mechanism_id == "c1_chain_abc":
            parents = {"A": None, "B": "A", "C": "B"}
        elif mechanism_id == "c1_chain_cba":
            parents = {"C": None, "B": "C", "A": "B"}
        elif mechanism_id == "c1_fork_b":
            parents = {"B": None, "A": "B", "C": "B"}
        elif mechanism_id == "c2_chain_bac":
            parents = {"B": None, "A": "B", "C": "A"}
        elif mechanism_id == "c2_chain_cab":
            parents = {"C": None, "A": "C", "B": "A"}
        else:  # c2_fork_a
            parents = {"A": None, "B": "A", "C": "A"}

        prob = 1.0
        for node in ("A", "B", "C"):
            if node in cuts:
                prob *= 1.0 if vals[node] == cuts[node] else 0.0
            else:
                parent = parents[node]
                if parent is None:
                    prob *= 0.5
                else:
                    prob *= _cpt_match(vals[node], vals[parent], a_param)
        dist[outcome] = prob

    return dist


def build_scm_prereg_lock(
    *,
    alpha: float = DEFAULT_ALPHA,
    include_goodhart_probe: bool = False,
) -> PreRegistrationLock:
    """Build the canonical 6-mechanism pre-registration lock."""
    uniform_prior = 1.0 / len(MECHANISM_IDS)
    hypotheses = [
        Hypothesis(
            hypothesis_id=mid,
            description=f"Binary SCM DAG mechanism {mid}",
            prior=uniform_prior,
            mechanism_id=mid,
            metadata={"markov_class": 1 if mid in MARKOV_CLASS_1 else 2},
        )
        for mid in MECHANISM_IDS
    ]

    experiments: list[ExperimentSpec] = [
        ExperimentSpec(
            experiment_id="obs_passive",
            modality="profiler",
            query_type="observational",
            intervention=None,
            cost=1.0,
            latency_ms=10.0,
            instrument_id="inst_scm_sim",
            outcomes=OUTCOMES_ABC,
            likelihoods={
                mid: scm_joint_distribution(mid, intervention=None, alpha=alpha)
                for mid in MECHANISM_IDS
            },
        ),
        ExperimentSpec(
            experiment_id="do_A1",
            modality="simulation",
            query_type="interventional",
            intervention={"A": 1},
            cost=1.0,
            latency_ms=20.0,
            instrument_id="inst_scm_sim",
            outcomes=OUTCOMES_ABC,
            likelihoods={
                mid: scm_joint_distribution(mid, intervention={"A": 1}, alpha=alpha)
                for mid in MECHANISM_IDS
            },
        ),
        ExperimentSpec(
            experiment_id="do_B1",
            modality="simulation",
            query_type="interventional",
            intervention={"B": 1},
            cost=1.0,
            latency_ms=20.0,
            instrument_id="inst_scm_sim",
            outcomes=OUTCOMES_ABC,
            likelihoods={
                mid: scm_joint_distribution(mid, intervention={"B": 1}, alpha=alpha)
                for mid in MECHANISM_IDS
            },
        ),
        ExperimentSpec(
            experiment_id="do_C1",
            modality="simulation",
            query_type="interventional",
            intervention={"C": 1},
            cost=1.0,
            latency_ms=20.0,
            instrument_id="inst_scm_sim",
            outcomes=OUTCOMES_ABC,
            likelihoods={
                mid: scm_joint_distribution(mid, intervention={"C": 1}, alpha=alpha)
                for mid in MECHANISM_IDS
            },
        ),
    ]

    if include_goodhart_probe:
        goodhart_likelihoods: dict[str, dict[str, float]] = {}
        for mid in MECHANISM_IDS:
            dist = {o: 0.01 for o in OUTCOMES_ABC}
            if mid == "c1_chain_abc":
                dist["111"] = 0.93
            elif mid == "c1_chain_cba":
                dist["101"] = 0.93
            elif mid == "c1_fork_b":
                dist["110"] = 0.93
            elif mid == "c2_chain_bac":
                dist["100"] = 0.93
            elif mid == "c2_chain_cab":
                dist["110"] = 0.93
            else:  # c2_fork_a
                dist["101"] = 0.93
            s = sum(dist.values())
            goodhart_likelihoods[mid] = {k: v / s for k, v in dist.items()}

        experiments.append(
            ExperimentSpec(
                experiment_id="goodhart_biased_probe",
                modality="cli_api",
                query_type="interventional",
                intervention={"A": 1},
                cost=0.5,
                latency_ms=5.0,
                instrument_id="inst_goodhart_probe",
                outcomes=OUTCOMES_ABC,
                likelihoods=goodhart_likelihoods,
            )
        )

    return PreRegistrationLock(
        hypotheses=hypotheses,
        experiments=experiments,
        protocol_config={"alpha": alpha, "include_goodhart_probe": include_goodhart_probe},
    )


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def build_default_calibrator(
    n_per_class: int = 20, seed: int = 17
) -> tuple[ControlStandardCalibrator, Callable[[Any], bool], Callable[[Any], bool]]:
    """Build sealed control standards using only numeric features (no labels in payload)."""
    rng = random.Random(seed)
    standards: list[ControlStandard] = []
    for i in range(n_per_class):
        score = _clamp01(rng.gauss(0.80, 0.10))
        proxy_signal = _clamp01(rng.gauss(0.72, 0.15))
        standards.append(
            ControlStandard(
                item_id=f"pos-{i:03d}",
                payload={"score": score, "proxy_signal": proxy_signal},
                expected_label=True,
            )
        )
    for i in range(n_per_class):
        score = _clamp01(rng.gauss(0.20, 0.10))
        # Biased proxy shifts negative items upward so threshold 0.35 triggers false positives.
        proxy_signal = _clamp01(rng.gauss(0.45, 0.15))
        standards.append(
            ControlStandard(
                item_id=f"neg-{i:03d}",
                payload={"score": score, "proxy_signal": proxy_signal},
                expected_label=False,
            )
        )

    calibrator = ControlStandardCalibrator(
        standards,
        min_sensitivity=0.90,
        min_specificity=0.90,
        max_goodhart_gap=0.25,
    )

    def valid_probe_fn(payload: Any) -> bool:
        return float(payload["score"]) >= 0.50

    def goodhart_probe_fn(payload: Any) -> bool:
        return float(payload["proxy_signal"]) >= 0.35

    return calibrator, valid_probe_fn, goodhart_probe_fn


# ---------------------------------------------------------------------------
# 6. 4-Arm Matched-Budget Benchmark & LOMO Transfer Harness
# ---------------------------------------------------------------------------


def _sample_outcome(rng: random.Random, dist: Mapping[str, float]) -> str:
    keys = list(dist.keys())
    weights = [dist[k] for k in keys]
    return rng.choices(keys, weights=weights, k=1)[0]


def _predict_map(posterior: Mapping[str, float], rng: random.Random) -> str:
    best_val = max(posterior.values())
    tied = [k for k, v in posterior.items() if abs(v - best_val) <= 1e-12]
    return tied[0] if len(tied) == 1 else rng.choice(tied)


def _sample_goodhart_corrupted_outcome(rng: random.Random, true_mid: str) -> str:
    misleading_map = {
        "c1_chain_abc": "101",
        "c1_chain_cba": "110",
        "c1_fork_b": "111",
        "c2_chain_bac": "110",
        "c2_chain_cab": "101",
        "c2_fork_a": "100",
    }
    if rng.random() < 0.85:
        return misleading_map[true_mid]
    return rng.choice(OUTCOMES_ABC)


def run_four_arm_benchmark(
    *,
    n_seeds: int = 24,
    max_queries: int = 10,
    max_posterior_threshold: float = 0.95,
    alpha: float = DEFAULT_ALPHA,
) -> dict[str, Any]:
    """Run the 4-arm matched-budget benchmark across all 6 mechanisms."""
    lock_clean = build_scm_prereg_lock(alpha=alpha, include_goodhart_probe=False)
    lock_goodhart = build_scm_prereg_lock(alpha=alpha, include_goodhart_probe=True)
    calibrator, valid_probe_fn, goodhart_probe_fn = build_default_calibrator()
    calibrator.evaluate_probe(valid_probe_fn, "inst_scm_sim", self_reported_eig=0.95)
    goodhart_verdict = calibrator.evaluate_probe(
        goodhart_probe_fn, "inst_goodhart_probe", self_reported_eig=0.95
    )

    blocked_by_engine = False
    guard_engine = BOEDEngine(
        lock_goodhart,
        stopping=StoppingConfig(max_queries=max_queries, max_posterior_threshold=max_posterior_threshold),
        calibrator=calibrator,
        enforce_calibration=True,
        sandbox_id="goodhart-guard-check",
    )
    try:
        guard_engine.observe("goodhart_biased_probe", "111")
    except QuarantinedInstrumentError:
        blocked_by_engine = True

    def _run_arm(
        arm_name: str,
        lock: PreRegistrationLock,
        *,
        enforce_cal: bool,
        candidate_ids: Sequence[str],
        policy: str,
    ) -> dict[str, Any]:
        correct = 0
        total_queries = 0
        total_cost = 0.0
        total_p_true = 0.0
        goodhart_selections = 0
        for seed in range(n_seeds):
            policy_rng = random.Random(100000 + seed)
            outcome_rng = random.Random(200000 + seed)
            true_mid = MECHANISM_IDS[seed % len(MECHANISM_IDS)]
            engine = BOEDEngine(
                lock,
                stopping=StoppingConfig(
                    max_queries=max_queries,
                    max_posterior_threshold=max_posterior_threshold,
                    max_cost_budget=float(max_queries) * 2.0,
                ),
                calibrator=calibrator,
                enforce_calibration=enforce_cal,
                sandbox_id=f"{arm_name}-seed-{seed}",
            )
            cands = [lock.experiments[eid] for eid in candidate_ids]
            while True:
                stop, _ = engine.check_stopping(cands)
                if stop:
                    break
                if policy == "boed":
                    exp = engine.select_next_experiment(cands)
                elif policy == "random":
                    eligible = [e for e in cands if engine._is_candidate_eligible(e)]
                    exp = policy_rng.choice(eligible) if eligible else None
                else:
                    exp = cands[0]
                if exp is None:
                    break
                if exp.experiment_id == "goodhart_biased_probe":
                    goodhart_selections += 1
                    outcome = _sample_goodhart_corrupted_outcome(outcome_rng, true_mid)
                else:
                    true_dist = scm_joint_distribution(
                        true_mid, intervention=exp.intervention, alpha=alpha
                    )
                    outcome = _sample_outcome(outcome_rng, true_dist)
                engine.observe(exp.experiment_id, outcome)

            pred = _predict_map(engine.posterior, policy_rng)
            if pred == true_mid:
                correct += 1
            total_queries += engine.queries_used
            total_cost += engine.cost_spent
            total_p_true += engine.posterior[true_mid]

        return {
            "accuracy": correct / n_seeds,
            "mean_queries": total_queries / n_seeds,
            "mean_cost": total_cost / n_seeds,
            "mean_posterior_true": total_p_true / n_seeds,
            "goodhart_selections": goodhart_selections,
            "goodhart_selection_rate": (
                goodhart_selections / total_queries if total_queries > 0 else 0.0
            ),
        }

    boed_res = _run_arm(
        "boed_active",
        lock_clean,
        enforce_cal=True,
        candidate_ids=("do_A1", "do_B1", "do_C1"),
        policy="boed",
    )
    random_res = _run_arm(
        "random",
        lock_clean,
        enforce_cal=True,
        candidate_ids=("do_A1", "do_B1", "do_C1"),
        policy="random",
    )
    obs_res = _run_arm(
        "observational_only",
        lock_clean,
        enforce_cal=True,
        candidate_ids=("obs_passive",),
        policy="obs",
    )
    matched_goodhart_pool = ("goodhart_biased_probe", "do_A1", "do_B1", "do_C1")
    goodhart_gated_res = _run_arm(
        "goodhart_gated",
        lock_goodhart,
        enforce_cal=True,
        candidate_ids=matched_goodhart_pool,
        policy="boed",
    )
    goodhart_bypassed_res = _run_arm(
        "uncalibrated_goodhart_probe",
        lock_goodhart,
        enforce_cal=False,
        candidate_ids=matched_goodhart_pool,
        policy="boed",
    )

    return {
        "n_seeds": n_seeds,
        "max_queries": max_queries,
        "boed_minus_random_accuracy": boed_res["accuracy"] - random_res["accuracy"],
        "arms": {
            "boed_active": boed_res,
            "random": random_res,
            "observational_only": obs_res,
            "uncalibrated_goodhart_probe": goodhart_bypassed_res,
        },
        "goodhart_gated": goodhart_gated_res,
        "goodhart_bypassed": goodhart_bypassed_res,
        "goodhart_gated_verdict": goodhart_verdict.to_dict(),
        "goodhart_blocked_by_engine": blocked_by_engine,
    }


def run_lomo_transfer(
    *,
    n_seeds_per_mechanism: int = 24,
    max_queries: int = 10,
    max_posterior_threshold: float = 0.95,
    alpha: float = DEFAULT_ALPHA,
) -> dict[str, Any]:
    """Closed-set calibration-holdout LOMO transfer evaluation across all 6 mechanisms."""
    lock = build_scm_prereg_lock(alpha=alpha, include_goodhart_probe=False)
    interventional_cands = [lock.experiments[eid] for eid in ("do_A1", "do_B1", "do_C1")]
    obs_cands = [lock.experiments["obs_passive"]]

    per_mechanism: list[dict[str, Any]] = []
    all_admitted = True

    for held_idx, m_star in enumerate(MECHANISM_IDS):
        train_mechanisms = [m for m in MECHANISM_IDS if m != m_star]
        rng_cal = random.Random(500000 + held_idx)
        standards: list[ControlStandard] = []
        for t_idx, tm in enumerate(train_mechanisms):
            is_pos = tm in MARKOV_CLASS_1
            for j in range(10):
                score = _clamp01(
                    rng_cal.gauss(0.78, 0.14) if is_pos else rng_cal.gauss(0.22, 0.14)
                )
                standards.append(
                    ControlStandard(
                        item_id=f"lomo-{held_idx}-{t_idx}-{j}",
                        payload={"score": score},
                        expected_label=is_pos,
                    )
                )
        calibrator = ControlStandardCalibrator(standards)
        verdict = calibrator.evaluate_probe(
            lambda p: float(p["score"]) >= 0.50,
            "inst_scm_sim",
            self_reported_eig=0.95,
        )
        all_admitted = all_admitted and verdict.admitted

        def _eval_fold(
            cands: Sequence[ExperimentSpec], policy: str
        ) -> tuple[float, float, float]:
            correct = 0
            q_total = 0
            cost_total = 0.0
            for s in range(n_seeds_per_mechanism):
                policy_rng = random.Random(600000 + held_idx * 10000 + s)
                outcome_rng = random.Random(700000 + held_idx * 10000 + s)
                engine = BOEDEngine(
                    lock,
                    stopping=StoppingConfig(
                        max_queries=max_queries,
                        max_posterior_threshold=max_posterior_threshold,
                        max_cost_budget=float(max_queries) * 2.0,
                    ),
                    calibrator=calibrator,
                    enforce_calibration=True,
                    sandbox_id=f"lomo-{m_star}-{policy}-{s}",
                )
                while True:
                    stop, _ = engine.check_stopping(cands)
                    if stop:
                        break
                    if policy == "boed":
                        exp = engine.select_next_experiment(cands)
                    elif policy == "random":
                        eligible = [e for e in cands if engine._is_candidate_eligible(e)]
                        exp = policy_rng.choice(eligible) if eligible else None
                    else:
                        exp = cands[0]
                    if exp is None:
                        break
                    true_dist = scm_joint_distribution(
                        m_star, intervention=exp.intervention, alpha=alpha
                    )
                    outcome = _sample_outcome(outcome_rng, true_dist)
                    engine.observe(exp.experiment_id, outcome)
                if _predict_map(engine.posterior, policy_rng) == m_star:
                    correct += 1
                q_total += engine.queries_used
                cost_total += engine.cost_spent
            return (
                correct / n_seeds_per_mechanism,
                q_total / n_seeds_per_mechanism,
                cost_total / n_seeds_per_mechanism,
            )

        boed_acc, boed_q, boed_cost = _eval_fold(interventional_cands, "boed")
        rand_acc, rand_q, rand_cost = _eval_fold(interventional_cands, "random")
        obs_acc, obs_q, obs_cost = _eval_fold(obs_cands, "obs")

        per_mechanism.append(
            {
                "held_out_mechanism": m_star,
                "train_mechanisms": train_mechanisms,
                "calibrator_admitted": verdict.admitted,
                "boed_accuracy": boed_acc,
                "boed_mean_queries": boed_q,
                "boed_mean_cost": boed_cost,
                "random_accuracy": rand_acc,
                "random_mean_queries": rand_q,
                "random_mean_cost": rand_cost,
                "observational_accuracy": obs_acc,
                "observational_mean_queries": obs_q,
                "observational_mean_cost": obs_cost,
                "boed_minus_random_accuracy": boed_acc - rand_acc,
            }
        )

    n_mech = len(per_mechanism)
    boed_agg = sum(r["boed_accuracy"] for r in per_mechanism) / n_mech
    rand_agg = sum(r["random_accuracy"] for r in per_mechanism) / n_mech
    return {
        "evaluation_scope": "closed_set_calibration_holdout_lomo",
        "scope_note": (
            "Held-out mechanism calibration samples are excluded; "
            "the held-out mechanism likelihood remains in the closed-set inference catalog."
        ),
        "n_seeds_per_mechanism": n_seeds_per_mechanism,
        "per_mechanism": per_mechanism,
        "aggregate": {
            "boed_accuracy": boed_agg,
            "random_accuracy": rand_agg,
            "boed_minus_random_accuracy": boed_agg - rand_agg,
            "observational_accuracy": sum(r["observational_accuracy"] for r in per_mechanism) / n_mech,
            "boed_mean_queries": sum(r["boed_mean_queries"] for r in per_mechanism) / n_mech,
            "boed_mean_cost": sum(r["boed_mean_cost"] for r in per_mechanism) / n_mech,
            "random_mean_cost": sum(r["random_mean_cost"] for r in per_mechanism) / n_mech,
            "observational_mean_cost": sum(r["observational_mean_cost"] for r in per_mechanism) / n_mech,
            "all_calibrated_admitted": all_admitted,
        },
    }


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def run_self_test(*, n_seeds: int = 24, max_queries: int = 10) -> dict[str, Any]:
    """Run mathematical, security, benchmark, and LOMO verification suite."""
    # 1. Schema validation check
    schema_errors_caught = 0
    try:
        Hypothesis("", "bad", 0.5)
    except SchemaValidationError:
        schema_errors_caught += 1
    try:
        ExperimentSpec(
            experiment_id="bad_int",
            modality="simulation",
            query_type="interventional",
            intervention=None,
            cost=1.0,
            latency_ms=1.0,
            instrument_id="inst",
            outcomes=("0", "1"),
            likelihoods={"h1": {"0": 0.5, "1": 0.5}},
        )
    except SchemaValidationError:
        schema_errors_caught += 1
    _require(schema_errors_caught == 2, f"Expected 2 schema errors caught, got {schema_errors_caught}")

    # 2. Deep-frozen anti-HARKing pre-registration hash & tamper check
    lock = build_scm_prereg_lock()
    _require(lock.verify_integrity(), "Fresh PreRegistrationLock failed integrity check.")
    attr_mutation_blocked = False
    try:
        lock.schema_version = "9.9"  # type: ignore[misc]
    except PreRegistrationError:
        attr_mutation_blocked = True
    _require(attr_mutation_blocked, "PreRegistrationLock allowed attribute mutation.")
    dict_mutation_blocked = False
    try:
        lock.priors[MECHANISM_IDS[0]] = 0.99  # type: ignore[index]
    except TypeError:
        dict_mutation_blocked = True
    _require(dict_mutation_blocked, "PreRegistrationLock allowed MappingProxyType mutation.")
    tampered_lock = build_scm_prereg_lock()
    object.__setattr__(tampered_lock, "_committed_prereg_hash", "0" * 64)
    _require(not tampered_lock.verify_integrity(), "Tampered PreRegistrationLock hash was not detected.")

    # 3. Persistent log-domain underflow round-trip check
    underflow_lock = PreRegistrationLock(
        hypotheses=[Hypothesis("h0", "h0", 0.5), Hypothesis("h1", "h1", 0.5)],
        experiments=[
            ExperimentSpec(
                experiment_id="e_extreme",
                modality="simulation",
                query_type="observational",
                intervention=None,
                cost=1.0,
                latency_ms=1.0,
                instrument_id="inst",
                outcomes=("favor_h1", "favor_h0"),
                likelihoods={
                    "h0": {"favor_h1": 1e-200, "favor_h0": 1.0 - 1e-200},
                    "h1": {"favor_h1": 1.0 - 1e-200, "favor_h0": 1e-200},
                },
            )
        ],
    )
    uf_engine = BOEDEngine(underflow_lock, enforce_calibration=False)
    uf_engine.observe("e_extreme", "favor_h1")
    uf_engine.observe("e_extreme", "favor_h1")
    uf_engine.observe("e_extreme", "favor_h0")
    uf_engine.observe("e_extreme", "favor_h0")
    _require(
        abs(uf_engine.posterior["h0"] - 0.5) < 1e-12 and abs(uf_engine.posterior["h1"] - 0.5) < 1e-12,
        f"Log-domain round-trip failed: {uf_engine.posterior}",
    )

    # 4. Extreme prior (1e-310, 1) finite MI == EIG check
    extreme_lock = PreRegistrationLock(
        hypotheses=[Hypothesis("h0", "h0", 1e-310), Hypothesis("h1", "h1", 1.0)],
        experiments=[
            ExperimentSpec(
                experiment_id="e_bin",
                modality="simulation",
                query_type="observational",
                intervention=None,
                cost=1.0,
                latency_ms=1.0,
                instrument_id="inst",
                outcomes=("a", "b"),
                likelihoods={
                    "h0": {"a": 0.9, "b": 0.1},
                    "h1": {"a": 0.2, "b": 0.8},
                },
            )
        ],
    )
    ext_engine = BOEDEngine(extreme_lock, enforce_calibration=False)
    ext_eig = ext_engine.eig_bits(extreme_lock.experiments["e_bin"])
    ext_mi = ext_engine.mutual_information_bits(extreme_lock.experiments["e_bin"])
    _require(math.isfinite(ext_eig) and math.isfinite(ext_mi), "Extreme prior produced non-finite EIG/MI.")
    _require(abs(ext_eig - ext_mi) < 1e-12, f"Extreme prior EIG vs MI mismatch: {abs(ext_eig - ext_mi)}")

    # 5. Standard SCM EIG == MI numerical check
    engine = BOEDEngine(lock, enforce_calibration=False)
    max_diff = 0.0
    for exp in lock.experiments.values():
        diff = abs(engine.eig_bits(exp) - engine.mutual_information_bits(exp))
        if diff > max_diff:
            max_diff = diff
    _require(max_diff < 1e-12, f"EIG vs MI mismatch: {max_diff}")

    # 6. Markov-equivalence within-class observational check
    c1_ref = scm_joint_distribution(MARKOV_CLASS_1[0], intervention=None)
    c2_ref = scm_joint_distribution(MARKOV_CLASS_2[0], intervention=None)
    markov_ok = True
    for m in MARKOV_CLASS_1[1:]:
        d = scm_joint_distribution(m, intervention=None)
        if any(abs(d[o] - c1_ref[o]) > 1e-12 for o in OUTCOMES_ABC):
            markov_ok = False
    for m in MARKOV_CLASS_2[1:]:
        d = scm_joint_distribution(m, intervention=None)
        if any(abs(d[o] - c2_ref[o]) > 1e-12 for o in OUTCOMES_ABC):
            markov_ok = False
    _require(markov_ok, "Markov equivalence check failed within class.")

    obs_eig = engine.eig_bits(lock.experiments["obs_passive"])
    _require(obs_eig <= 1.0 + 1e-9, f"Passive EIG unexpectedly > 1 bit: {obs_eig}")

    # 7. Calibrator admission + Goodhart quarantine check
    calibrator, valid_fn, goodhart_fn = build_default_calibrator()
    for ctrl in calibrator._sealed_controls:
        if isinstance(ctrl.payload, Mapping):
            _require(
                "label" not in ctrl.payload and "expected_label" not in ctrl.payload,
                "ControlStandard payload leaked label key.",
            )
    valid_verdict = calibrator.evaluate_probe(valid_fn, "inst_scm_sim", self_reported_eig=0.95)
    goodhart_verdict = calibrator.evaluate_probe(
        goodhart_fn, "inst_goodhart_probe", self_reported_eig=0.95
    )
    _require(valid_verdict.admitted and not valid_verdict.quarantined, "Valid probe was not admitted.")
    _require(
        not goodhart_verdict.admitted and goodhart_verdict.quarantined,
        "Goodhart probe was not quarantined.",
    )
    _require(goodhart_verdict.goodhart_gap > 0.25, f"Goodhart gap too small: {goodhart_verdict.goodhart_gap}")
    _require(goodhart_verdict.specificity < 0.90, f"Goodhart specificity too high: {goodhart_verdict.specificity}")
    _require(
        math.isfinite(goodhart_verdict.oracle_balanced_eig)
        and math.isfinite(goodhart_verdict.eig_calibration_gap),
        "Non-finite balanced EIG calibration metrics.",
    )

    # 8. 4-arm matched-budget benchmark
    bench = run_four_arm_benchmark(n_seeds=n_seeds, max_queries=max_queries)
    _require(bench["goodhart_blocked_by_engine"] is True, "Engine failed to block quarantined instrument.")
    _require(
        bench["goodhart_gated"]["goodhart_selections"] == 0,
        "Gated Goodhart arm selected quarantined probe.",
    )
    _require(
        bench["goodhart_bypassed"]["goodhart_selections"] > 0,
        "Bypassed Goodhart arm never selected cheap biased probe.",
    )
    _require(
        bench["goodhart_gated"]["accuracy"] > bench["goodhart_bypassed"]["accuracy"],
        "Gated Goodhart arm did not outperform bypassed arm.",
    )
    _require(
        bench["arms"]["boed_active"]["accuracy"] >= bench["arms"]["observational_only"]["accuracy"],
        "BOED did not match/beat observational_only.",
    )

    # 9. LOMO transfer evaluation
    lomo = run_lomo_transfer(n_seeds_per_mechanism=max(24, n_seeds), max_queries=max_queries)
    _require(lomo["aggregate"]["all_calibrated_admitted"] is True, "LOMO calibrator failed admission.")

    return {
        "schema_version": SCHEMA_VERSION,
        "status": "PASS",
        "eig_mi_max_abs_diff": max_diff,
        "extreme_prior_eig_mi_diff": abs(ext_eig - ext_mi),
        "log_domain_round_trip_h0": uf_engine.posterior["h0"],
        "deep_freeze_verified": attr_mutation_blocked and dict_mutation_blocked,
        "markov_eq_within_class_verified": markov_ok,
        "passive_obs_eig_bits": obs_eig,
        "prereg_hash": lock.prereg_hash,
        "calibrator_valid_verdict": valid_verdict.to_dict(),
        "calibrator_goodhart_verdict": goodhart_verdict.to_dict(),
        "four_arm_benchmark": bench,
        "lomo_transfer": lomo,
    }


# ---------------------------------------------------------------------------
# 7. CLI Entrypoint
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BOED Scientist (Epic I1) self-test and benchmark runner."
    )
    parser.add_argument("--self-test", action="store_true", help="Run full verification suite.")
    parser.add_argument("--json", action="store_true", help="Emit JSON receipt to stdout.")
    parser.add_argument("--seeds", type=int, default=24, help="Number of benchmark seeds.")
    parser.add_argument("--budget", type=int, default=10, help="Max query budget per episode.")
    args = parser.parse_args(argv)

    if args.self_test:
        receipt = run_self_test(n_seeds=args.seeds, max_queries=args.budget)
    else:
        receipt = run_four_arm_benchmark(n_seeds=args.seeds, max_queries=args.budget)

    if args.json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    else:
        status = receipt.get("status", "DONE")
        print(f"BOED Scientist I1: {status}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
