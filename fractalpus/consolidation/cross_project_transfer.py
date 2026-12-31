"""Offline privacy-airlocked cross-project knowledge consolidation and transfer.

Provides differentially private, k-anonymous knowledge capsule export with
closed-airlock noninterference and fail-closed privacy/path scanning, plus
tempered-prior capsule import with optional BeliefSupersessionGraph provenance
logging and ReopenRadarRegistry deferral of low-confidence patterns.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import random
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fractalpus.consolidation.supersession_graph import BeliefSupersessionGraph
from fractalpus.reopen_radar.registry import ReopenRadarRegistry
from fractalpus.stigmergic_board.privacy import (
    DRIVE_LOCAL_PATH_RE,
    POSIX_HOME_PATH_RE,
    WINDOWS_USER_PATH_RE,
    PrivacyViolationError,
    validate_no_secrets,
)

SupersessionGraph = BeliefSupersessionGraph

CAPSULE_SCHEMA_VERSION = "CrossProjectKnowledgeCapsuleV1"
_SOURCE_HASH_SALT = "fractalpus:airlock:v1:"
_WHITELISTED_FIELDS: frozenset[str] = frozenset(
    {
        "pattern_key",
        "kind",
        "score",
        "factor_key",
        "prior_prob",
        "calibration_key",
        "calibration_value",
    }
)
_LOCAL_PATH_PATTERNS: tuple[tuple[str, Any], ...] = (
    ("drive_local_path", DRIVE_LOCAL_PATH_RE),
    ("windows_user_path", WINDOWS_USER_PATH_RE),
    ("posix_home_path", POSIX_HOME_PATH_RE),
)


class AirlockPrivacyError(ValueError):
    """Raised when a capsule or identifier violates privacy, path, or digest checks."""


class PrivacyBudgetExceededError(ValueError):
    """Raised when an export would exceed the configured epsilon budget."""


def _canonical_json(payload: Mapping[str, Any]) -> str:
    """Serialize a mapping deterministically for hashing and privacy scanning."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _compute_capsule_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest over a capsule payload without capsule_sha256."""
    unsigned = {k: v for k, v in payload.items() if k != "capsule_sha256"}
    return hashlib.sha256(_canonical_json(unsigned).encode("utf-8")).hexdigest()


def _scan_privacy_and_paths(*values: str) -> None:
    """Fail-closed scan for secrets, raw images, and local filesystem paths."""
    non_empty = [str(v) for v in values if v]
    if not non_empty:
        return
    try:
        validate_no_secrets(*non_empty)
    except PrivacyViolationError as exc:
        raise AirlockPrivacyError(str(exc)) from exc
    for value in non_empty:
        for label, pattern in _LOCAL_PATH_PATTERNS:
            if pattern.search(value):
                raise AirlockPrivacyError(
                    f"Airlock rejected payload containing local path ({label})."
                )


def _laplace_noise(rng: random.Random, scale: float) -> float:
    """Sample zero-mean Laplace noise deterministically from ``rng``."""
    u = rng.uniform(-0.5, 0.5)
    return -scale * math.copysign(1.0, u) * math.log(max(1.0 - 2.0 * abs(u), 1e-15))


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """Clamp a finite float into ``[lo, hi]``."""
    return min(hi, max(lo, float(value)))


def _is_finite_real(value: Any) -> bool:
    """Return True if ``value`` is a finite int/float (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


@dataclass
class PrivacyBudgetLedger:
    """Tracks cumulative differential-privacy epsilon expenditure fail-closed."""

    max_epsilon: float = 5.0
    spent_epsilon: float = 0.0

    def __post_init__(self) -> None:
        if not _is_finite_real(self.max_epsilon) or float(self.max_epsilon) <= 0.0:
            raise ValueError(f"max_epsilon must be a finite float > 0, got {self.max_epsilon!r}")
        if not _is_finite_real(self.spent_epsilon) or float(self.spent_epsilon) < 0.0:
            raise ValueError(
                f"spent_epsilon must be a finite float >= 0, got {self.spent_epsilon!r}"
            )
        self.max_epsilon = float(self.max_epsilon)
        self.spent_epsilon = float(self.spent_epsilon)

    def remaining(self) -> float:
        """Return remaining epsilon budget, clamped to zero."""
        return max(0.0, self.max_epsilon - self.spent_epsilon)

    def consume(self, delta_epsilon: float) -> float:
        """Atomically charge ``delta_epsilon`` against the ledger and return remaining budget."""
        if not _is_finite_real(delta_epsilon) or float(delta_epsilon) < 0.0:
            raise ValueError(
                f"delta_epsilon must be a finite float >= 0, got {delta_epsilon!r}"
            )
        delta = float(delta_epsilon)
        if self.spent_epsilon + delta > self.max_epsilon + 1e-12:
            raise PrivacyBudgetExceededError(
                f"Privacy budget exceeded: spent={self.spent_epsilon:.6f}, "
                f"delta={delta:.6f}, max={self.max_epsilon:.6f}"
            )
        self.spent_epsilon += delta
        return self.remaining()

    def to_dict(self) -> dict[str, Any]:
        """Serialize ledger state to a plain dictionary."""
        return {
            "max_epsilon": self.max_epsilon,
            "spent_epsilon": self.spent_epsilon,
            "remaining_epsilon": self.remaining(),
        }


@dataclass
class CrossProjectKnowledgeCapsuleV1:
    """Signed, privacy-airlocked cross-project knowledge transfer capsule."""

    schema_version: str = CAPSULE_SCHEMA_VERSION
    source_project_hash: str = ""
    airlock_mode: str = "closed"
    k_anonymity: int = 5
    epsilon_count: float = 1.0
    epsilon_mean: float = 1.0
    epsilon_spent: float = 0.0
    suppressed_count: int = 0
    patterns: list[dict[str, Any]] = field(default_factory=list)
    factor_priors: dict[str, list[float]] = field(default_factory=dict)
    calibration_priors: dict[str, float] = field(default_factory=dict)
    created_at_utc: str = "2026-01-01T00:00:00Z"
    capsule_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize the capsule into a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "source_project_hash": self.source_project_hash,
            "airlock_mode": self.airlock_mode,
            "k_anonymity": self.k_anonymity,
            "epsilon_count": self.epsilon_count,
            "epsilon_mean": self.epsilon_mean,
            "epsilon_spent": self.epsilon_spent,
            "suppressed_count": self.suppressed_count,
            "patterns": [dict(p) for p in self.patterns],
            "factor_priors": {k: list(v) for k, v in self.factor_priors.items()},
            "calibration_priors": dict(self.calibration_priors),
            "created_at_utc": self.created_at_utc,
            "capsule_sha256": self.capsule_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrossProjectKnowledgeCapsuleV1:
        """Construct a capsule instance from a mapping payload."""
        if not isinstance(data, Mapping):
            raise ValueError(f"Capsule payload must be a mapping, got {type(data).__name__}")
        raw_patterns = data.get("patterns", [])
        raw_factors = data.get("factor_priors", {})
        raw_calibration = data.get("calibration_priors", {})
        if not isinstance(raw_patterns, list):
            raise ValueError("Capsule field 'patterns' must be a list")
        if not isinstance(raw_factors, Mapping):
            raise ValueError("Capsule field 'factor_priors' must be a mapping")
        if not isinstance(raw_calibration, Mapping):
            raise ValueError("Capsule field 'calibration_priors' must be a mapping")

        k_anonymity = data.get("k_anonymity", 5)
        if isinstance(k_anonymity, bool) or not isinstance(k_anonymity, int):
            raise ValueError(
                f"Capsule field 'k_anonymity' must be an int (not bool), got {k_anonymity!r}"
            )
        suppressed_count = data.get("suppressed_count", 0)
        if isinstance(suppressed_count, bool) or not isinstance(suppressed_count, int):
            raise ValueError(
                f"Capsule field 'suppressed_count' must be an int (not bool), got {suppressed_count!r}"
            )
        epsilon_count = data.get("epsilon_count", 1.0)
        if not _is_finite_real(epsilon_count):
            raise ValueError(
                f"Capsule field 'epsilon_count' must be a finite real (not bool), got {epsilon_count!r}"
            )
        epsilon_mean = data.get("epsilon_mean", 1.0)
        if not _is_finite_real(epsilon_mean):
            raise ValueError(
                f"Capsule field 'epsilon_mean' must be a finite real (not bool), got {epsilon_mean!r}"
            )
        epsilon_spent = data.get("epsilon_spent", 0.0)
        if not _is_finite_real(epsilon_spent):
            raise ValueError(
                f"Capsule field 'epsilon_spent' must be a finite real (not bool), got {epsilon_spent!r}"
            )

        factor_priors: dict[str, list[float]] = {}
        for k, v in raw_factors.items():
            if not isinstance(v, Sequence) or isinstance(v, (str, bytes)):
                continue
            cleaned: list[float] = []
            for x in v:
                if not _is_finite_real(x):
                    raise ValueError(
                        f"Capsule field 'factor_priors[{k!r}]' must contain only finite reals (not bool), got {x!r}"
                    )
                cleaned.append(float(x))
            factor_priors[str(k)] = cleaned

        calibration_priors: dict[str, float] = {}
        for k, v in raw_calibration.items():
            if not _is_finite_real(v):
                raise ValueError(
                    f"Capsule field 'calibration_priors[{k!r}]' must be a finite real (not bool), got {v!r}"
                )
            calibration_priors[str(k)] = float(v)

        return cls(
            schema_version=str(data.get("schema_version", CAPSULE_SCHEMA_VERSION)),
            source_project_hash=str(data.get("source_project_hash", "")),
            airlock_mode=str(data.get("airlock_mode", "closed")),
            k_anonymity=k_anonymity,
            epsilon_count=float(epsilon_count),
            epsilon_mean=float(epsilon_mean),
            epsilon_spent=float(epsilon_spent),
            suppressed_count=suppressed_count,
            patterns=[dict(p) for p in raw_patterns if isinstance(p, Mapping)],
            factor_priors=factor_priors,
            calibration_priors=calibration_priors,
            created_at_utc=str(data.get("created_at_utc", "2026-01-01T00:00:00Z")),
            capsule_sha256=str(data.get("capsule_sha256", "")),
        )

    def verify_digest(self) -> bool:
        """Verify the canonical SHA-256 digest in constant time."""
        if not self.capsule_sha256:
            return False
        expected = _compute_capsule_sha256(self.to_dict())
        return hmac.compare_digest(expected, self.capsule_sha256)


def _extract_whitelisted_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Copy only explicitly whitelisted fields from a record mapping."""
    return {k: record[k] for k in _WHITELISTED_FIELDS if k in record}


def _normalize_distribution(values: Sequence[float]) -> list[float]:
    """Clamp distribution entries away from zero and normalize to sum to 1.0."""
    clamped = [max(float(v), 1e-6) for v in values]
    total = sum(clamped)
    return [v / total for v in clamped]


def export_knowledge_capsule(
    project_a_records: Sequence[Mapping[str, Any]],
    *,
    project_b_records: Sequence[Mapping[str, Any]] = (),
    airlock_open: bool = False,
    k_anonymity: int = 5,
    epsilon_count: float = 1.0,
    epsilon_mean: float = 1.0,
    budget_ledger: PrivacyBudgetLedger | None = None,
    seed: int = 42,
    source_project_id: str = "project_a",
    created_at_utc: str = "2026-01-01T00:00:00Z",
) -> CrossProjectKnowledgeCapsuleV1:
    """Export a differentially private, k-anonymous knowledge capsule.

    When ``airlock_open`` is ``False``, ``project_b_records`` is never iterated,
    inspected, counted, or hashed (closed-airlock noninterference).
    """
    if isinstance(k_anonymity, bool) or not isinstance(k_anonymity, int) or k_anonymity < 1:
        raise ValueError(f"k_anonymity must be an integer >= 1, got {k_anonymity!r}")
    if not _is_finite_real(epsilon_count) or float(epsilon_count) <= 0.0:
        raise ValueError(f"epsilon_count must be a finite float > 0, got {epsilon_count!r}")
    if not _is_finite_real(epsilon_mean) or float(epsilon_mean) <= 0.0:
        raise ValueError(f"epsilon_mean must be a finite float > 0, got {epsilon_mean!r}")

    eps_count = float(epsilon_count)
    eps_mean = float(epsilon_mean)
    delta_epsilon = float(eps_count + eps_mean)

    # Closed-airlock noninterference: only touch project_b_records when explicitly opened.
    combined_records: list[Mapping[str, Any]] = list(project_a_records)
    if airlock_open:
        combined_records.extend(project_b_records)

    pattern_scores: dict[str, list[float]] = defaultdict(list)
    pattern_kinds: dict[str, Counter[str]] = defaultdict(Counter)
    factor_vectors: dict[str, list[list[float]]] = defaultdict(list)
    calibration_values: dict[str, list[float]] = defaultdict(list)
    retained_strings: list[str] = []

    for raw_record in combined_records:
        if not isinstance(raw_record, Mapping):
            continue
        rec = _extract_whitelisted_record(raw_record)

        if "pattern_key" in rec and rec["pattern_key"] is not None:
            pattern_key = str(rec["pattern_key"])
            kind = str(rec.get("kind", "pattern"))
            retained_strings.append(pattern_key)
            retained_strings.append(kind)
            raw_score = rec.get("score", 0.0)
            score = _clamp(float(raw_score), 0.0, 1.0) if _is_finite_real(raw_score) else 0.0
            pattern_scores[pattern_key].append(score)
            pattern_kinds[pattern_key][kind] += 1

        if "factor_key" in rec and rec["factor_key"] is not None and "prior_prob" in rec:
            factor_key = str(rec["factor_key"])
            retained_strings.append(factor_key)
            raw_prior = rec["prior_prob"]
            if _is_finite_real(raw_prior):
                p = _clamp(float(raw_prior), 1e-6, 1.0 - 1e-6)
                factor_vectors[factor_key].append([p, 1.0 - p])
            elif isinstance(raw_prior, Sequence) and not isinstance(raw_prior, (str, bytes)):
                vec = [float(x) for x in raw_prior if _is_finite_real(x)]
                if vec:
                    factor_vectors[factor_key].append(_normalize_distribution(vec))

        if (
            "calibration_key" in rec
            and rec["calibration_key"] is not None
            and "calibration_value" in rec
        ):
            cal_key = str(rec["calibration_key"])
            retained_strings.append(cal_key)
            raw_cal = rec["calibration_value"]
            if _is_finite_real(raw_cal):
                calibration_values[cal_key].append(_clamp(float(raw_cal), 0.0, 1.0))

    # Fail-closed privacy & local-path scan on all retained identifiers before release.
    _scan_privacy_and_paths(*retained_strings)

    source_project_hash = hashlib.sha256(
        f"{_SOURCE_HASH_SALT}{source_project_id}".encode()
    ).hexdigest()[:24]

    rng = random.Random(seed)
    suppressed_count = 0
    patterns: list[dict[str, Any]] = []
    factor_priors: dict[str, list[float]] = {}
    calibration_priors: dict[str, float] = {}

    for pattern_key in sorted(pattern_scores):
        scores = pattern_scores[pattern_key]
        true_count = len(scores)
        if true_count < k_anonymity:
            suppressed_count += 1
            continue
        dp_count = max(0.0, float(true_count) + _laplace_noise(rng, 1.0 / eps_count))
        mean_raw = sum(scores) / true_count
        dp_mean = _clamp(
            mean_raw + _laplace_noise(rng, 1.0 / (true_count * eps_mean)),
            0.0,
            1.0,
        )
        variance = sum((s - mean_raw) ** 2 for s in scores) / true_count
        kind_counts = pattern_kinds[pattern_key]
        dominant_kind = sorted(kind_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        patterns.append(
            {
                "pattern_key": pattern_key,
                "kind": dominant_kind,
                "support_count": dp_count,
                "mean_score": dp_mean,
                "score_variance": variance,
            }
        )

    for factor_key in sorted(factor_vectors):
        vectors = factor_vectors[factor_key]
        true_count = len(vectors)
        if true_count < k_anonymity:
            suppressed_count += 1
            continue
        dim = len(vectors[0])
        aligned = [v for v in vectors if len(v) == dim]
        if len(aligned) < k_anonymity:
            suppressed_count += 1
            continue
        n = len(aligned)
        avg_vec = [sum(v[i] for v in aligned) / n for i in range(dim)]
        noisy_vec = [
            max(1e-6, avg_vec[i] + _laplace_noise(rng, 1.0 / (n * eps_mean)))
            for i in range(dim)
        ]
        factor_priors[factor_key] = _normalize_distribution(noisy_vec)

    for cal_key in sorted(calibration_values):
        vals = calibration_values[cal_key]
        true_count = len(vals)
        if true_count < k_anonymity:
            suppressed_count += 1
            continue
        mean_cal = sum(vals) / true_count
        calibration_priors[cal_key] = _clamp(
            mean_cal + _laplace_noise(rng, 1.0 / (true_count * eps_mean)),
            0.0,
            1.0,
        )

    payload_without_sha: dict[str, Any] = {
        "schema_version": CAPSULE_SCHEMA_VERSION,
        "source_project_hash": source_project_hash,
        "airlock_mode": "open" if airlock_open else "closed",
        "k_anonymity": k_anonymity,
        "epsilon_count": eps_count,
        "epsilon_mean": eps_mean,
        "epsilon_spent": delta_epsilon,
        "suppressed_count": suppressed_count,
        "patterns": patterns,
        "factor_priors": factor_priors,
        "calibration_priors": calibration_priors,
        "created_at_utc": str(created_at_utc),
    }

    # Final fail-closed scan on the full serialized capsule payload.
    _scan_privacy_and_paths(_canonical_json(payload_without_sha))

    capsule_sha256 = _compute_capsule_sha256(payload_without_sha)
    capsule = CrossProjectKnowledgeCapsuleV1(
        schema_version=CAPSULE_SCHEMA_VERSION,
        source_project_hash=source_project_hash,
        airlock_mode="open" if airlock_open else "closed",
        k_anonymity=k_anonymity,
        epsilon_count=eps_count,
        epsilon_mean=eps_mean,
        epsilon_spent=delta_epsilon,
        suppressed_count=suppressed_count,
        patterns=patterns,
        factor_priors=factor_priors,
        calibration_priors=calibration_priors,
        created_at_utc=str(created_at_utc),
        capsule_sha256=capsule_sha256,
    )

    if budget_ledger is not None:
        budget_ledger.consume(delta_epsilon)

    return capsule


def import_knowledge_capsule(
    capsule: CrossProjectKnowledgeCapsuleV1 | Mapping[str, Any],
    *,
    rho: float = 0.35,
    rho_max: float = 0.5,
    supersession_graph: BeliefSupersessionGraph | Any | None = None,
    radar_registry: ReopenRadarRegistry | Any | None = None,
    low_confidence_threshold: float = 0.6,
    expiry_days: int = 30,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate and import a knowledge capsule with tempered priors and provenance.

    All digest, privacy/path, and hyperparameter checks execute fail-closed before
    any mutation of ``supersession_graph`` or ``radar_registry``.
    """
    if isinstance(capsule, Mapping):
        capsule_obj = CrossProjectKnowledgeCapsuleV1.from_dict(capsule)
    elif isinstance(capsule, CrossProjectKnowledgeCapsuleV1):
        capsule_obj = capsule
    else:
        raise ValueError(
            f"capsule must be CrossProjectKnowledgeCapsuleV1 or Mapping, got {type(capsule).__name__}"
        )

    if not capsule_obj.verify_digest():
        raise AirlockPrivacyError("Tampered capsule digest")

    _scan_privacy_and_paths(_canonical_json(capsule_obj.to_dict()))

    if not _is_finite_real(rho) or not _is_finite_real(rho_max):
        raise ValueError(f"rho and rho_max must be finite floats, got rho={rho!r}, rho_max={rho_max!r}")
    rho_f = float(rho)
    rho_max_f = float(rho_max)
    if not (0.0 < rho_f <= rho_max_f < 1.0):
        raise ValueError(
            f"Expected 0.0 < rho <= rho_max < 1.0, got rho={rho_f!r}, rho_max={rho_max_f!r}"
        )
    if isinstance(expiry_days, bool) or not isinstance(expiry_days, int) or expiry_days <= 0:
        raise ValueError(f"expiry_days must be an integer > 0, got {expiry_days!r}")
    if not _is_finite_real(low_confidence_threshold) or not (
        0.0 <= float(low_confidence_threshold) <= 1.0
    ):
        raise ValueError(
            "low_confidence_threshold must be a finite real in [0.0, 1.0], "
            f"got {low_confidence_threshold!r}"
        )
    low_conf_f = float(low_confidence_threshold)

    tempered_priors: dict[str, list[float]] = {}
    for factor_key, p_global in sorted(capsule_obj.factor_priors.items()):
        validated_p: list[float] = []
        for p_i in p_global:
            if not _is_finite_real(p_i) or float(p_i) <= 0.0:
                raise ValueError(
                    f"factor_priors[{factor_key!r}] entries must be finite reals > 0.0, got {p_i!r}"
                )
            validated_p.append(float(p_i))
        weights = [math.exp(rho_f * math.log(max(p_i, 1e-12))) for p_i in validated_p]
        total = sum(weights)
        tempered_priors[factor_key] = [w / total for w in weights] if total > 0.0 else []

    expiry_utc = (datetime.now(timezone.utc) + timedelta(days=expiry_days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    deferred_low_confidence: list[dict[str, Any]] = []
    for p in capsule_obj.patterns:
        raw_mean_score = p.get("mean_score", 0.0)
        if not _is_finite_real(raw_mean_score):
            raise ValueError(
                f"pattern mean_score must be a finite real (not bool), got {raw_mean_score!r}"
            )
        if float(raw_mean_score) < low_conf_f:
            deferred_low_confidence.append(dict(p))
    patterns_accepted = len(capsule_obj.patterns) - len(deferred_low_confidence)

    edge_preview: dict[str, str] = {
        "belief_id": f"local_prior:{capsule_obj.source_project_hash}",
        "superseded_by": f"transfer_prior:{capsule_obj.capsule_sha256[:16]}",
        "reason": "tempered_cross_project_transfer_prior",
        "expiry_utc": expiry_utc,
        "evidence_digest": capsule_obj.capsule_sha256,
    }
    would_log_provenance: list[dict[str, str]] = [edge_preview]

    if not dry_run:
        if supersession_graph is not None:
            supersession_graph.add_edge(
                belief_id=edge_preview["belief_id"],
                superseded_by=edge_preview["superseded_by"],
                reason=edge_preview["reason"],
                expiry_utc=edge_preview["expiry_utc"],
                evidence_digest=edge_preview["evidence_digest"],
            )
        if radar_registry is not None:
            for pattern in deferred_low_confidence:
                pattern_key = str(pattern.get("pattern_key", ""))
                kind = str(pattern.get("kind", "pattern"))
                mean_score = float(pattern.get("mean_score", 0.0))
                radar_registry.register(
                    hypothesis_id=f"transfer:{capsule_obj.capsule_sha256[:12]}:{pattern_key}",
                    title=f"Deferred transferred pattern: {pattern_key}",
                    description=(
                        f"Low-confidence cross-project pattern '{pattern_key}' "
                        f"(kind={kind}) deferred pending local evidence."
                    ),
                    reason_deferred=(
                        f"mean_score {mean_score:.4f} < threshold {low_confidence_threshold:.4f}"
                    ),
                    expiry_utc=expiry_utc,
                    status="dormant",
                    tags=("cross_project_transfer", "low_confidence", kind),
                    metadata={
                        "capsule_sha256": capsule_obj.capsule_sha256,
                        "pattern_key": pattern_key,
                        "mean_score": mean_score,
                        "rho": rho_f,
                    },
                )

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "capsule_sha256": capsule_obj.capsule_sha256,
        "source_project_hash": capsule_obj.source_project_hash,
        "airlock_mode": capsule_obj.airlock_mode,
        "rho": rho_f,
        "rho_max": rho_max_f,
        "expiry_utc": expiry_utc,
        "tempered_priors": tempered_priors,
        "would_log_provenance": would_log_provenance,
        "deferred_low_confidence": deferred_low_confidence,
        "patterns_accepted": patterns_accepted,
    }


__all__ = [
    "CAPSULE_SCHEMA_VERSION",
    "AirlockPrivacyError",
    "CrossProjectKnowledgeCapsuleV1",
    "PrivacyBudgetExceededError",
    "PrivacyBudgetLedger",
    "SupersessionGraph",
    "export_knowledge_capsule",
    "import_knowledge_capsule",
]
