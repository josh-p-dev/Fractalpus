"""Adaptive freshness decay and Jev-box confidence scorer for cached visual grounding."""

from __future__ import annotations

import math
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from fractalpus.world_fabric.adaptive_decay_calibrator import (
    AdaptiveDecayCalibrator,
    DecayCalibrationReceipt,
    compute_calibrated_half_life,
    compute_calibrated_pixel_decay_rate,
)

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

DECISION_HIT_FRESH = "hit_fresh"
DECISION_VERIFY_GEAR1 = "verify_gear1"
DECISION_EVICT_STALE = "evict_stale"

DEFAULT_SOURCE_WEIGHTS: dict[str, float] = {
    "jev": 1.0,
    "uia": 0.92,
    "som": 0.88,
}


def _clamp01(value: float) -> float:
    """Clamp a finite numeric value into ``[0.0, 1.0]``; fail closed on bool/NaN/Inf."""
    if isinstance(value, bool):
        raise TypeError(f"value must be a finite float, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"value must be finite, got {value!r}")
    if numeric < 0.0:
        return 0.0
    if numeric > 1.0:
        return 1.0
    return numeric


def _clamp_non_negative_int(value: int) -> int:
    """Validate that an integer count is non-negative (fail-closed)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"count must be a non-negative int, got {value!r}")
    if value < 0:
        raise ValueError(f"count must be >= 0, got {value!r}")
    return value


def _validate_finite_non_negative_float(name: str, value: float) -> float:
    """Validate that ``value`` is a finite float >= 0.0 (fail-closed)."""
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite non-negative float, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"{name} must be finite and >= 0.0, got {value!r}")
    return numeric


def _validate_finite_positive_float(name: str, value: float) -> float:
    """Validate that ``value`` is a finite float > 0.0 (fail-closed)."""
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite positive float, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"{name} must be finite and > 0.0, got {value!r}")
    return numeric


def compute_region_pixel_delta(
    before: bytes | bytearray | memoryview,
    after: bytes | bytearray | memoryview,
) -> float:
    """Compute the normalized differing-byte ratio in ``[0.0, 1.0]`` for two raw buffers.

    - Both empty buffers return ``0.0``.
    - One empty and one non-empty buffer return ``1.0``.
    - Differing lengths count every extra trailing byte as a mismatch,
      dividing by ``max(len(before), len(after))``.
    """
    b_view = memoryview(before)
    a_view = memoryview(after)
    b_len = len(b_view)
    a_len = len(a_view)
    if b_len == 0 and a_len == 0:
        return 0.0
    if b_len == 0 or a_len == 0:
        return 1.0
    total = max(b_len, a_len)
    overlap = min(b_len, a_len)
    differing = sum(1 for i in range(overlap) if b_view[i] != a_view[i])
    differing += abs(b_len - a_len)
    return _clamp01(differing / total)


@dataclass(frozen=True)
class CachedGroundingEntry:
    """A cached UI grounding entry scored by the freshness decay policy."""

    entry_id: str
    label: str
    base_confidence: float
    source: str = "jev"
    cached_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "entry_id", str(self.entry_id))
        object.__setattr__(self, "label", str(self.label))
        object.__setattr__(self, "base_confidence", _clamp01(self.base_confidence))
        object.__setattr__(self, "source", str(self.source or "jev").strip().lower())
        object.__setattr__(
            self,
            "cached_at",
            _validate_finite_non_negative_float("cached_at", self.cached_at),
        )
        if not isinstance(self.metadata, dict):
            object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        """Serialize this grounding entry to a plain JSON-safe dictionary."""
        return {
            "entry_id": self.entry_id,
            "label": self.label,
            "base_confidence": self.base_confidence,
            "source": self.source,
            "cached_at": self.cached_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> CachedGroundingEntry:
        """Construct a ``CachedGroundingEntry`` from a mapping."""
        metadata_raw = data.get("metadata")
        metadata = dict(metadata_raw) if isinstance(metadata_raw, Mapping) else {}
        return cls(
            entry_id=str(data.get("entry_id", "")),
            label=str(data.get("label", "")),
            base_confidence=float(data.get("base_confidence", 0.0)),
            source=str(data.get("source", "jev")),
            cached_at=float(data.get("cached_at", 0.0)),
            metadata=metadata,
        )


@dataclass(frozen=True)
class FreshnessSignals:
    """Observed surface and input signals used to decay a cached grounding entry."""

    pixel_delta_magnitude: float = 0.0
    focus_transitions: int = 0
    input_mutations: int = 0
    elapsed_seconds: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "pixel_delta_magnitude",
            _clamp01(self.pixel_delta_magnitude),
        )
        object.__setattr__(
            self,
            "focus_transitions",
            _clamp_non_negative_int(self.focus_transitions),
        )
        object.__setattr__(
            self,
            "input_mutations",
            _clamp_non_negative_int(self.input_mutations),
        )
        if self.elapsed_seconds is not None:
            object.__setattr__(
                self,
                "elapsed_seconds",
                _validate_finite_non_negative_float(
                    "elapsed_seconds", self.elapsed_seconds
                ),
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize signals to a plain JSON-safe dictionary."""
        return {
            "pixel_delta_magnitude": self.pixel_delta_magnitude,
            "focus_transitions": self.focus_transitions,
            "input_mutations": self.input_mutations,
            "elapsed_seconds": self.elapsed_seconds,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> FreshnessSignals:
        """Construct ``FreshnessSignals`` from a mapping."""
        elapsed_raw = data.get("elapsed_seconds")
        elapsed = None if elapsed_raw is None else float(elapsed_raw)
        return cls(
            pixel_delta_magnitude=float(data.get("pixel_delta_magnitude", 0.0)),
            focus_transitions=int(data.get("focus_transitions", 0)),
            input_mutations=int(data.get("input_mutations", 0)),
            elapsed_seconds=elapsed,
        )


@dataclass(frozen=True)
class FreshnessDecision:
    """Result of evaluating a single cached grounding entry."""

    entry_id: str
    label: str
    source: str
    decision: str
    effective_confidence: float
    base_confidence: float
    source_weight: float
    age_factor: float
    pixel_penalty: float
    focus_penalty: float
    input_penalty: float
    elapsed_seconds: float
    reason: str
    model_slug: str = MODEL_SLUG_JEV_1_16_0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this decision to a plain JSON-safe dictionary."""
        return {
            "entry_id": self.entry_id,
            "label": self.label,
            "source": self.source,
            "decision": self.decision,
            "effective_confidence": self.effective_confidence,
            "base_confidence": self.base_confidence,
            "source_weight": self.source_weight,
            "age_factor": self.age_factor,
            "pixel_penalty": self.pixel_penalty,
            "focus_penalty": self.focus_penalty,
            "input_penalty": self.input_penalty,
            "elapsed_seconds": self.elapsed_seconds,
            "reason": self.reason,
            "model_slug": self.model_slug,
        }


@dataclass(frozen=True)
class BatchDecayResult:
    """Aggregated outcome of evaluating a batch of cached grounding entries."""

    total: int
    fresh: list[FreshnessDecision]
    needs_verify: list[FreshnessDecision]
    evicted: list[FreshnessDecision]
    eviction_rate: float
    mean_effective_confidence: float
    decision_histogram: dict[str, int]
    decisions: list[FreshnessDecision]

    def to_dict(self) -> dict[str, Any]:
        """Serialize this batch result to a plain JSON-safe dictionary."""
        return {
            "total": self.total,
            "fresh": [d.to_dict() for d in self.fresh],
            "needs_verify": [d.to_dict() for d in self.needs_verify],
            "evicted": [d.to_dict() for d in self.evicted],
            "eviction_rate": self.eviction_rate,
            "mean_effective_confidence": self.mean_effective_confidence,
            "decision_histogram": dict(self.decision_histogram),
            "decisions": [d.to_dict() for d in self.decisions],
        }


@dataclass(frozen=True)
class FreshnessPolicy:
    """Adaptive decay policy governing cached grounding confidence."""

    half_life_seconds: float = 30.0
    pixel_decay_rate: float = 2.0
    focus_decay_rate: float = 0.35
    input_decay_rate: float = 0.55
    fresh_threshold: float = 0.78
    verify_threshold: float = 0.42
    pixel_evict_threshold: float = 0.45
    pixel_verify_threshold: float = 0.02
    focus_evict_threshold: int = 3
    input_evict_threshold: int = 2
    source_weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_SOURCE_WEIGHTS)
    )
    default_source_weight: float = 0.80
    model_slug: str = MODEL_SLUG_JEV_1_16_0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "half_life_seconds",
            _validate_finite_positive_float("half_life_seconds", self.half_life_seconds),
        )
        object.__setattr__(
            self,
            "pixel_decay_rate",
            _validate_finite_non_negative_float("pixel_decay_rate", self.pixel_decay_rate),
        )
        object.__setattr__(
            self,
            "focus_decay_rate",
            _validate_finite_non_negative_float("focus_decay_rate", self.focus_decay_rate),
        )
        object.__setattr__(
            self,
            "input_decay_rate",
            _validate_finite_non_negative_float("input_decay_rate", self.input_decay_rate),
        )
        object.__setattr__(self, "fresh_threshold", _clamp01(self.fresh_threshold))
        object.__setattr__(self, "verify_threshold", _clamp01(self.verify_threshold))
        object.__setattr__(self, "pixel_evict_threshold", _clamp01(self.pixel_evict_threshold))
        object.__setattr__(self, "pixel_verify_threshold", _clamp01(self.pixel_verify_threshold))
        object.__setattr__(self, "focus_evict_threshold", _clamp_non_negative_int(self.focus_evict_threshold))
        object.__setattr__(self, "input_evict_threshold", _clamp_non_negative_int(self.input_evict_threshold))
        object.__setattr__(self, "default_source_weight", _clamp01(self.default_source_weight))
        normalized_weights = {
            str(k).strip().lower(): _clamp01(v) for k, v in self.source_weights.items()
        }
        object.__setattr__(self, "source_weights", normalized_weights)
        if self.fresh_threshold < self.verify_threshold:
            raise ValueError(
                f"fresh_threshold ({self.fresh_threshold}) must be >= "
                f"verify_threshold ({self.verify_threshold})"
            )
        if self.pixel_evict_threshold < self.pixel_verify_threshold:
            raise ValueError(
                f"pixel_evict_threshold ({self.pixel_evict_threshold}) must be >= "
                f"pixel_verify_threshold ({self.pixel_verify_threshold})"
            )

    def resolve_source_weight(self, source: str) -> float:
        """Return the configured reliability weight for ``source``."""
        key = str(source or "").strip().lower()
        return self.source_weights.get(key, self.default_source_weight)

    def calibrated_for_churn(
        self,
        dirty_tile_churn_rate: float = 0.0,
        *,
        sensitivity: float = 1.0,
        calibrator: AdaptiveDecayCalibrator | None = None,
    ) -> FreshnessPolicy:
        """Return a copy of this policy with half-life and pixel decay calibrated to churn."""
        if calibrator is not None:
            receipt = calibrator.current_receipt()
            calibrated_half_life = receipt.calibrated_half_life_seconds
            churn_for_pixel = receipt.ema_churn_rate
            sens_for_pixel = receipt.sensitivity
        else:
            calibrated_half_life = compute_calibrated_half_life(
                self.half_life_seconds,
                dirty_tile_churn_rate,
                sensitivity=sensitivity,
            )
            churn_for_pixel = dirty_tile_churn_rate
            sens_for_pixel = sensitivity
        calibrated_pixel = compute_calibrated_pixel_decay_rate(
            self.pixel_decay_rate,
            churn_for_pixel,
            sensitivity=sens_for_pixel,
        )
        return replace(
            self,
            half_life_seconds=calibrated_half_life,
            pixel_decay_rate=calibrated_pixel,
        )

    def evaluate(
        self,
        entry: CachedGroundingEntry,
        signals: FreshnessSignals | None = None,
        *,
        now_ts: float | None = None,
    ) -> FreshnessDecision:
        """Score a cached grounding entry and return a deterministic 3-outcome decision."""
        sig = signals if signals is not None else FreshnessSignals()
        if sig.elapsed_seconds is not None:
            elapsed = _validate_finite_non_negative_float(
                "elapsed_seconds", sig.elapsed_seconds
            )
        elif now_ts is not None:
            validated_now = _validate_finite_non_negative_float("now_ts", now_ts)
            validated_cached = _validate_finite_non_negative_float(
                "entry.cached_at", entry.cached_at
            )
            if validated_now < validated_cached:
                raise ValueError(
                    f"now_ts ({validated_now}) must be >= entry.cached_at ({validated_cached})"
                )
            elapsed = validated_now - validated_cached
        else:
            elapsed = 0.0

        source_weight = self.resolve_source_weight(entry.source)
        age_factor = 0.5 ** (elapsed / self.half_life_seconds)

        pixel_factor = math.exp(-self.pixel_decay_rate * sig.pixel_delta_magnitude)
        pixel_penalty = _clamp01(1.0 - pixel_factor)

        focus_factor = math.exp(-self.focus_decay_rate * sig.focus_transitions)
        focus_penalty = _clamp01(1.0 - focus_factor)

        input_factor = math.exp(-self.input_decay_rate * sig.input_mutations)
        input_penalty = _clamp01(1.0 - input_factor)

        effective_confidence = _clamp01(
            entry.base_confidence
            * source_weight
            * age_factor
            * pixel_factor
            * focus_factor
            * input_factor
        )

        reasons: list[str] = []
        if entry.base_confidence <= 0.0:
            reasons.append("zero_base_confidence")
        if sig.pixel_delta_magnitude >= self.pixel_evict_threshold:
            reasons.append("pixel_delta_evict_threshold")
        if sig.focus_transitions >= self.focus_evict_threshold:
            reasons.append("focus_evict_threshold")
        if sig.input_mutations >= self.input_evict_threshold:
            reasons.append("input_evict_threshold")
        if effective_confidence < self.verify_threshold:
            reasons.append("below_verify_threshold")

        if reasons:
            decision = DECISION_EVICT_STALE
            reason = ",".join(reasons)
        elif (
            effective_confidence >= self.fresh_threshold
            and sig.pixel_delta_magnitude < self.pixel_verify_threshold
            and sig.focus_transitions == 0
            and sig.input_mutations == 0
        ):
            decision = DECISION_HIT_FRESH
            reason = "fresh_and_stable"
        else:
            decision = DECISION_VERIFY_GEAR1
            reason_parts: list[str] = []
            if sig.pixel_delta_magnitude >= self.pixel_verify_threshold:
                reason_parts.append("pixel_perturbation")
            if sig.focus_transitions > 0:
                reason_parts.append("focus_transition")
            if sig.input_mutations > 0:
                reason_parts.append("input_mutation")
            if effective_confidence < self.fresh_threshold:
                reason_parts.append("below_fresh_threshold")
            reason = ",".join(reason_parts) if reason_parts else "verify_recommended"

        return FreshnessDecision(
            entry_id=entry.entry_id,
            label=entry.label,
            source=entry.source,
            decision=decision,
            effective_confidence=effective_confidence,
            base_confidence=entry.base_confidence,
            source_weight=source_weight,
            age_factor=age_factor,
            pixel_penalty=pixel_penalty,
            focus_penalty=focus_penalty,
            input_penalty=input_penalty,
            elapsed_seconds=elapsed,
            reason=reason,
            model_slug=self.model_slug,
        )

    def summary(self) -> dict[str, Any]:
        """Return a JSON-safe summary of this policy's parameters."""
        return {
            "half_life_seconds": self.half_life_seconds,
            "pixel_decay_rate": self.pixel_decay_rate,
            "focus_decay_rate": self.focus_decay_rate,
            "input_decay_rate": self.input_decay_rate,
            "fresh_threshold": self.fresh_threshold,
            "verify_threshold": self.verify_threshold,
            "pixel_evict_threshold": self.pixel_evict_threshold,
            "pixel_verify_threshold": self.pixel_verify_threshold,
            "focus_evict_threshold": self.focus_evict_threshold,
            "input_evict_threshold": self.input_evict_threshold,
            "source_weights": dict(self.source_weights),
            "default_source_weight": self.default_source_weight,
            "model_slug": self.model_slug,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> FreshnessPolicy:
        """Construct a ``FreshnessPolicy`` from a partial mapping of overrides."""
        defaults = cls()
        source_weights_raw = data.get("source_weights")
        source_weights = (
            dict(source_weights_raw)
            if isinstance(source_weights_raw, Mapping)
            else dict(defaults.source_weights)
        )
        return cls(
            half_life_seconds=float(data.get("half_life_seconds", defaults.half_life_seconds)),
            pixel_decay_rate=float(data.get("pixel_decay_rate", defaults.pixel_decay_rate)),
            focus_decay_rate=float(data.get("focus_decay_rate", defaults.focus_decay_rate)),
            input_decay_rate=float(data.get("input_decay_rate", defaults.input_decay_rate)),
            fresh_threshold=float(data.get("fresh_threshold", defaults.fresh_threshold)),
            verify_threshold=float(data.get("verify_threshold", defaults.verify_threshold)),
            pixel_evict_threshold=float(
                data.get("pixel_evict_threshold", defaults.pixel_evict_threshold)
            ),
            pixel_verify_threshold=float(
                data.get("pixel_verify_threshold", defaults.pixel_verify_threshold)
            ),
            focus_evict_threshold=int(
                data.get("focus_evict_threshold", defaults.focus_evict_threshold)
            ),
            input_evict_threshold=int(
                data.get("input_evict_threshold", defaults.input_evict_threshold)
            ),
            source_weights=source_weights,
            default_source_weight=float(
                data.get("default_source_weight", defaults.default_source_weight)
            ),
            model_slug=str(data.get("model_slug", defaults.model_slug)),
        )


def decay_entries(
    entries: Sequence[CachedGroundingEntry],
    signals_by_id: Mapping[str, FreshnessSignals] | None = None,
    *,
    policy: FreshnessPolicy | None = None,
    now_ts: float | None = None,
) -> BatchDecayResult:
    """Evaluate a sequence of cached grounding entries and partition the outcomes."""
    active_policy = policy if policy is not None else FreshnessPolicy()
    signal_map = signals_by_id if signals_by_id is not None else {}

    decisions: list[FreshnessDecision] = []
    fresh: list[FreshnessDecision] = []
    needs_verify: list[FreshnessDecision] = []
    evicted: list[FreshnessDecision] = []

    for entry in entries:
        decision = active_policy.evaluate(
            entry,
            signal_map.get(entry.entry_id),
            now_ts=now_ts,
        )
        decisions.append(decision)
        if decision.decision == DECISION_HIT_FRESH:
            fresh.append(decision)
        elif decision.decision == DECISION_VERIFY_GEAR1:
            needs_verify.append(decision)
        else:
            evicted.append(decision)

    total = len(decisions)
    eviction_rate = (len(evicted) / total) if total > 0 else 0.0
    mean_confidence = (
        sum(d.effective_confidence for d in decisions) / total if total > 0 else 0.0
    )
    histogram = {
        DECISION_HIT_FRESH: len(fresh),
        DECISION_VERIFY_GEAR1: len(needs_verify),
        DECISION_EVICT_STALE: len(evicted),
    }

    return BatchDecayResult(
        total=total,
        fresh=fresh,
        needs_verify=needs_verify,
        evicted=evicted,
        eviction_rate=eviction_rate,
        mean_effective_confidence=mean_confidence,
        decision_histogram=histogram,
        decisions=decisions,
    )


def validate_uia_cache_entry(
    window_id: str,
    tree_hash: str,
    cached_tree_hash: str,
    *,
    age_ms: int = 0,
    ttl_ms: int = 5000,
    focus_changed: bool = False,
    geometry_changed: bool = False,
) -> dict[str, Any]:
    """Validate a read-only UIA perception cache entry via ``uia_cache_s0``."""
    from fractalpus.world_fabric.native_uia_cache_bridge import evaluate_uia_cache

    return evaluate_uia_cache(
        {
            "window_id": window_id,
            "tree_hash": tree_hash,
            "cached_tree_hash": cached_tree_hash,
            "age_ms": age_ms,
            "ttl_ms": ttl_ms,
            "focus_changed": focus_changed,
            "geometry_changed": geometry_changed,
        }
    )


def evaluate_entry_freshness_native(
    entry: CachedGroundingEntry,
    signals: FreshnessSignals | None = None,
    *,
    policy: FreshnessPolicy | None = None,
    now_ts: float | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Evaluate a cached grounding entry via ``freshness_decay_s0`` with stdlib fallback."""
    from fractalpus.world_fabric.native_freshness_decay_bridge import (
        evaluate_entry_freshness,
    )

    return evaluate_entry_freshness(
        entry,
        signals,
        policy=policy,
        now_ts=now_ts,
        prefer_native=prefer_native,
    )


class FreshnessBoundedGroundingCache:
    """Thread-safe cache for reusing freshness-bounded grounding decisions."""

    def __init__(
        self,
        policy: FreshnessPolicy | None = None,
        *,
        churn_calibrator: AdaptiveDecayCalibrator | None = None,
    ) -> None:
        self._policy = policy if policy is not None else FreshnessPolicy()
        self._churn_calibrator = churn_calibrator
        self._lock = threading.RLock()
        self._entries: dict[
            str, tuple[CachedGroundingEntry, FreshnessSignals | None]
        ] = {}
        self._memo: dict[str, tuple[tuple[Any, ...], FreshnessDecision]] = {}
        self._hits = 0
        self._misses = 0
        self._recomputations = 0
        self._evictions = 0
        self._invalidations = 0

    def put(
        self,
        entry: CachedGroundingEntry,
        signals: FreshnessSignals | None = None,
    ) -> None:
        """Store a grounding entry and optional signals, clearing any stale memo."""
        with self._lock:
            self._entries[entry.entry_id] = (entry, signals)
            self._memo.pop(entry.entry_id, None)

    def _active_policy_unlocked(self) -> FreshnessPolicy:
        if self._churn_calibrator is None:
            return self._policy
        return self._policy.calibrated_for_churn(calibrator=self._churn_calibrator)

    def record_churn(
        self,
        dirty_tile_churn_rate: float,
        *,
        observed_at: float | None = None,
    ) -> DecayCalibrationReceipt:
        """Record a dirty-tile churn observation on the attached calibrator."""
        with self._lock:
            if self._churn_calibrator is None:
                self._churn_calibrator = AdaptiveDecayCalibrator(
                    baseline_half_life_seconds=self._policy.half_life_seconds,
                    baseline_pixel_decay_rate=self._policy.pixel_decay_rate,
                )
            return self._churn_calibrator.observe(
                dirty_tile_churn_rate,
                observed_at=observed_at,
            )

    def get_or_evaluate(
        self,
        entry_id: str,
        *,
        signals: FreshnessSignals | None = None,
        now_ts: float | None = None,
    ) -> FreshnessDecision | None:
        """Return a memoized or freshly evaluated ``FreshnessDecision`` for ``entry_id``."""
        with self._lock:
            item = self._entries.get(entry_id)
            if item is None:
                self._misses += 1
                return None
            entry, stored_signals = item
            sig = (
                signals
                if signals is not None
                else (stored_signals if stored_signals is not None else FreshnessSignals())
            )
            active_policy = self._active_policy_unlocked()
            memo_key = (
                entry.cached_at,
                entry.base_confidence,
                entry.source,
                sig.pixel_delta_magnitude,
                sig.focus_transitions,
                sig.input_mutations,
                sig.elapsed_seconds,
                now_ts,
                active_policy.half_life_seconds,
                active_policy.pixel_decay_rate,
            )
            cached = self._memo.get(entry_id)
            if cached is not None and cached[0] == memo_key:
                self._hits += 1
                return cached[1]
            decision = active_policy.evaluate(entry, sig, now_ts=now_ts)
            self._recomputations += 1
            if decision.decision == DECISION_EVICT_STALE:
                self._evictions += 1
            self._memo[entry_id] = (memo_key, decision)
            return decision

    def invalidate(self, entry_id: str) -> bool:
        """Remove an entry and its memoized decision if present."""
        with self._lock:
            removed = self._entries.pop(entry_id, None) is not None
            self._memo.pop(entry_id, None)
            if removed:
                self._invalidations += 1
            return removed

    def evict_entry(self, entry_id: str) -> bool:
        """Alias for ``invalidate`` to remove an entry and its memoized decision."""
        return self.invalidate(entry_id)

    def prune_stale(
        self,
        *,
        now_ts: float | None = None,
        signals: FreshnessSignals | None = None,
    ) -> list[str]:
        """Evaluate all cached entries and remove those marked ``DECISION_EVICT_STALE``."""
        with self._lock:
            pruned: list[str] = []
            for entry_id, (entry, stored_signals) in list(self._entries.items()):
                sig = (
                    signals
                    if signals is not None
                    else (stored_signals if stored_signals is not None else FreshnessSignals())
                )
                active_policy = self._active_policy_unlocked()
                decision = active_policy.evaluate(entry, sig, now_ts=now_ts)
                if decision.decision == DECISION_EVICT_STALE:
                    self._entries.pop(entry_id, None)
                    self._memo.pop(entry_id, None)
                    self._evictions += 1
                    pruned.append(entry_id)
            return sorted(pruned)

    def reap_stale_with_profile(
        self,
        *,
        seat_id: str = "default",
        app_kind: str = "default",
        fps: float | None = None,
        churn_rate: float = 0.0,
        now_ts: float | None = None,
        signals: FreshnessSignals | None = None,
    ) -> dict[str, Any]:
        """Delegate stale-entry reaping to ``SeatFreshnessReaper`` using an app profile."""
        from fractalpus.world_fabric.seat_freshness_reaper import SeatFreshnessReaper

        reaper = SeatFreshnessReaper()
        with self._lock:
            for entry, stored_signals in self._entries.values():
                reaper.register(
                    seat_id,
                    entry,
                    app_kind=app_kind,
                    signals=stored_signals,
                    fps=fps,
                    churn_rate=churn_rate,
                )
            signals_map = {seat_id: signals} if signals is not None else None
            receipt = reaper.reap_stale(now_ts=now_ts, signals_by_seat=signals_map)
            seat_summary = receipt.per_seat.get(seat_id.strip())
            if seat_summary is not None:
                for entry_id in seat_summary.evicted_entry_ids:
                    self._entries.pop(entry_id, None)
                    self._memo.pop(entry_id, None)
                    self._evictions += 1
        return receipt.to_dict()

    def clear(self) -> None:
        """Clear all stored entries and memoized decisions."""
        with self._lock:
            self._entries.clear()
            self._memo.clear()

    def snapshot_stats(self) -> dict[str, int | float]:
        """Return a snapshot of cache hit/miss and evaluation counters."""
        with self._lock:
            total_lookups = self._hits + self._misses
            hit_rate = (self._hits / total_lookups) if total_lookups > 0 else 0.0
            return {
                "hits": self._hits,
                "misses": self._misses,
                "recomputations": self._recomputations,
                "evictions": self._evictions,
                "invalidations": self._invalidations,
                "cached_entries": len(self._entries),
                "hit_rate": hit_rate,
            }


@dataclass(frozen=True)
class HostedJevPerceptionReceipt:
    """Honest receipt for a hosted ``jev-1.16.0`` Vision perception call.

    Enforces ``execution_mode="hosted_api"`` and ``is_local=False`` so callers
    can never fabricate local or zero-cost Jev claims.
    """

    tile_key: str
    frame_version: int
    model_slug: str = MODEL_SLUG_JEV_1_16_0
    execution_mode: str = "hosted_api"
    is_local: bool = False
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    request_id: str = ""
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.tile_key, str) or not self.tile_key.strip():
            raise ValueError(f"tile_key must be a non-empty string, got {self.tile_key!r}")
        if (
            isinstance(self.frame_version, bool)
            or not isinstance(self.frame_version, int)
            or self.frame_version < 0
        ):
            raise ValueError(
                f"frame_version must be a non-negative int, got {self.frame_version!r}"
            )
        if self.is_local:
            raise ValueError(
                "Hosted Jev honesty violation: jev-1.16.0 runs via hosted API only "
                "(is_local=True is forbidden)"
            )
        if self.execution_mode != "hosted_api":
            raise ValueError(
                f"execution_mode must be 'hosted_api' for {MODEL_SLUG_JEV_1_16_0}, "
                f"got {self.execution_mode!r}"
            )
        _validate_finite_non_negative_float("latency_ms", self.latency_ms)
        _validate_finite_non_negative_float("cost_usd", self.cost_usd)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this hosted Jev receipt to a JSON-safe dictionary."""
        return {
            "tile_key": self.tile_key,
            "frame_version": self.frame_version,
            "model_slug": self.model_slug,
            "execution_mode": self.execution_mode,
            "is_local": self.is_local,
            "latency_ms": self.latency_ms,
            "cost_usd": self.cost_usd,
            "request_id": self.request_id,
            "receipt_sha256": self.receipt_sha256,
        }


def build_hosted_jev_receipt(
    tile_key: str,
    frame_version: int,
    *,
    latency_ms: float = 0.0,
    cost_usd: float = 0.0,
    request_id: str = "",
    model_slug: str = MODEL_SLUG_JEV_1_16_0,
    execution_mode: str = "hosted_api",
    is_local: bool = False,
) -> HostedJevPerceptionReceipt:
    """Construct a SHA-256-sealed honest receipt for a hosted ``jev-1.16.0`` call."""
    import hashlib
    import json

    receipt = HostedJevPerceptionReceipt(
        tile_key=tile_key,
        frame_version=frame_version,
        model_slug=model_slug,
        execution_mode=execution_mode,
        is_local=is_local,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        request_id=request_id,
    )
    payload = {k: v for k, v in receipt.to_dict().items() if k != "receipt_sha256"}
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return HostedJevPerceptionReceipt(
        tile_key=receipt.tile_key,
        frame_version=receipt.frame_version,
        model_slug=receipt.model_slug,
        execution_mode=receipt.execution_mode,
        is_local=receipt.is_local,
        latency_ms=receipt.latency_ms,
        cost_usd=receipt.cost_usd,
        request_id=receipt.request_id,
        receipt_sha256=digest,
    )
