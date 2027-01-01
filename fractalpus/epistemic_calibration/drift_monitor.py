"""Online Brier/ECE calibration drift monitor for epistemic verifiers.

Pure-Python 3.10+ standard-library module (safe under ``python -I``).
Reuses :func:`fractalpus.evolve_calibration.brier_score` and
:func:`fractalpus.evolve_calibration.ece_10bin` so metric math is never
duplicated. Tracks rolling windows of ``(predicted_prob, outcome, tier)`` for
any dynamically observed ``verifier_id`` and model tier (e.g. ``S1``, ``S2``,
or arbitrary runtime labels — no closed enum).
"""

from __future__ import annotations

import math
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.evolve_calibration import brier_score, ece_10bin

__all__ = [
    "CalibrationDriftMonitor",
    "CalibrationDriftReceipt",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}.")
    return value.strip()


def _validate_probability(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"{name} must be a finite number in [0.0, 1.0], got {value!r}."
        )
    try:
        pf = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite, got {value!r}.") from exc
    if not math.isfinite(pf) or not (0.0 <= pf <= 1.0):
        raise ValueError(
            f"{name} must be finite and in [0.0, 1.0], got {value!r}."
        )
    return pf


def _validate_outcome(value: Any, name: str = "outcome") -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be 0 or 1, got {value!r}.")  # noqa: TRY004
    try:
        vf = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be 0 or 1, got {value!r}.") from exc
    if not math.isfinite(vf) or vf not in (0.0, 1.0):
        raise ValueError(f"{name} must be 0 or 1, got {value!r}.")
    return int(vf)


def _validate_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {value!r}.")
    return value


def _validate_nonneg_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"{name} must be a non-negative finite number, got {value!r}."
        )
    try:
        vf = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite, got {value!r}.") from exc
    if not math.isfinite(vf) or vf < 0.0:
        raise ValueError(
            f"{name} must be a non-negative finite number, got {value!r}."
        )
    return vf


@dataclass(frozen=True)
class CalibrationDriftReceipt:
    """Honest, serializable snapshot of a verifier's calibration drift state."""

    receipt_id: str
    verifier_id: str
    tier: str
    sample_count: int
    brier: float | None
    ece: float | None
    overconfidence_bias: float | None
    baseline_brier: float
    brier_delta: float | None
    drift_detected: bool
    overconfident_flag: bool
    reason: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dictionary."""
        return {
            "receipt_id": self.receipt_id,
            "verifier_id": self.verifier_id,
            "tier": self.tier,
            "sample_count": self.sample_count,
            "brier": self.brier,
            "ece": self.ece,
            "overconfidence_bias": self.overconfidence_bias,
            "baseline_brier": self.baseline_brier,
            "brier_delta": self.brier_delta,
            "drift_detected": self.drift_detected,
            "overconfident_flag": self.overconfident_flag,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass
class _DriftWindowState:
    window: deque[tuple[float, int, str]]
    last_tier: str = "default"
    receipts: list[CalibrationDriftReceipt] = field(default_factory=list)


class CalibrationDriftMonitor:
    """Online rolling Brier/ECE calibration drift monitor.

    Tracks arbitrary dynamically observed ``verifier_id`` and ``tier`` values
    with zero closed enums. Flags calibration drift when rolling Brier delta
    or ECE exceeds configured thresholds, and flags overconfidence when signed
    overconfidence bias (``mean(p) - mean(y)``) exceeds its threshold or
    high-confidence misses accumulate inside the rolling window.
    """

    def __init__(
        self,
        *,
        window_size: int = 50,
        min_samples: int = 10,
        baseline_brier: float = 0.25,
        brier_drift_threshold: float = 0.05,
        ece_drift_threshold: float = 0.15,
        overconfidence_threshold: float = 0.15,
        high_conf_threshold: float = 0.85,
        high_conf_miss_limit: int = 2,
        n_bins: int = 10,
    ) -> None:
        self.window_size: int = _validate_positive_int(window_size, "window_size")
        self.min_samples: int = _validate_positive_int(min_samples, "min_samples")
        self.baseline_brier: float = _validate_probability(
            baseline_brier, "baseline_brier"
        )
        self.brier_drift_threshold: float = _validate_nonneg_finite(
            brier_drift_threshold, "brier_drift_threshold"
        )
        self.ece_drift_threshold: float = _validate_nonneg_finite(
            ece_drift_threshold, "ece_drift_threshold"
        )
        self.overconfidence_threshold: float = _validate_nonneg_finite(
            overconfidence_threshold, "overconfidence_threshold"
        )
        self.high_conf_threshold: float = _validate_probability(
            high_conf_threshold, "high_conf_threshold"
        )
        self.high_conf_miss_limit: int = _validate_positive_int(
            high_conf_miss_limit, "high_conf_miss_limit"
        )
        self.n_bins: int = _validate_positive_int(n_bins, "n_bins")
        self._states: dict[str, _DriftWindowState] = {}
        self._receipts: list[CalibrationDriftReceipt] = []

    def record(
        self,
        verifier_id: str,
        predicted_prob: float,
        outcome: float,
        tier: str = "default",
    ) -> CalibrationDriftReceipt:
        """Record one ``(predicted_prob, outcome, tier)`` observation and evaluate drift."""
        vid = _validate_nonempty_str(verifier_id, "verifier_id")
        prob = _validate_probability(predicted_prob, "predicted_prob")
        y = _validate_outcome(outcome, "outcome")
        norm_tier = _validate_nonempty_str(tier, "tier")

        state = self._states.get(vid)
        if state is None:
            state = _DriftWindowState(
                window=deque(maxlen=self.window_size),
                last_tier=norm_tier,
            )
            self._states[vid] = state
        state.window.append((prob, y, norm_tier))
        state.last_tier = norm_tier

        receipt = self._evaluate_state(vid, norm_tier, state)
        state.receipts.append(receipt)
        self._receipts.append(receipt)
        return receipt

    def evaluate(
        self,
        verifier_id: str,
        tier: str | None = None,
    ) -> CalibrationDriftReceipt:
        """Evaluate current calibration drift state for ``verifier_id`` without mutating."""
        vid = _validate_nonempty_str(verifier_id, "verifier_id")
        state = self._states.get(vid)
        if tier is not None:
            norm_tier = _validate_nonempty_str(tier, "tier")
        elif state is not None:
            norm_tier = state.last_tier
        else:
            norm_tier = "default"
        return self._evaluate_state(vid, norm_tier, state)

    def _evaluate_state(
        self,
        vid: str,
        tier: str,
        state: _DriftWindowState | None,
    ) -> CalibrationDriftReceipt:
        receipt_id = f"drift-{uuid.uuid4().hex[:12]}"
        ts = _utc_now_iso()
        if state is None or len(state.window) < self.min_samples:
            count = 0 if state is None else len(state.window)
            return CalibrationDriftReceipt(
                receipt_id=receipt_id,
                verifier_id=vid,
                tier=tier,
                sample_count=count,
                brier=None,
                ece=None,
                overconfidence_bias=None,
                baseline_brier=self.baseline_brier,
                brier_delta=None,
                drift_detected=False,
                overconfident_flag=False,
                reason="insufficient_samples",
                timestamp_utc=ts,
            )

        preds = [p for p, _, _ in state.window]
        ys = [y for _, y, _ in state.window]
        n = len(preds)

        brier = float(brier_score(preds, ys))
        ece_result = ece_10bin(preds, ys, n_bins=self.n_bins)
        ece = float(ece_result["ece"])
        overconfidence_bias = (sum(preds) / n) - (sum(ys) / n)
        brier_delta = brier - self.baseline_brier
        high_conf_misses = sum(
            1 for p, y in zip(preds, ys) if p >= self.high_conf_threshold and y == 0
        )

        reasons: list[str] = []
        brier_drifted = brier_delta > self.brier_drift_threshold
        ece_drifted = ece > self.ece_drift_threshold
        bias_overconf = overconfidence_bias > self.overconfidence_threshold
        hc_miss_overconf = high_conf_misses >= self.high_conf_miss_limit

        if brier_drifted:
            reasons.append("brier_drift_exceeded")
        if ece_drifted:
            reasons.append("ece_drift_exceeded")
        if bias_overconf:
            reasons.append("overconfidence_bias_exceeded")
        if hc_miss_overconf:
            reasons.append("high_confidence_misses")

        overconfident_flag = bias_overconf or hc_miss_overconf
        drift_detected = brier_drifted or ece_drifted or hc_miss_overconf
        reason = ",".join(reasons) if reasons else "calibrated"

        return CalibrationDriftReceipt(
            receipt_id=receipt_id,
            verifier_id=vid,
            tier=tier,
            sample_count=n,
            brier=brier,
            ece=ece,
            overconfidence_bias=overconfidence_bias,
            baseline_brier=self.baseline_brier,
            brier_delta=brier_delta,
            drift_detected=drift_detected,
            overconfident_flag=overconfident_flag,
            reason=reason,
            timestamp_utc=ts,
        )

    def get_receipts(
        self,
        *,
        verifier_id: str | None = None,
        tier: str | None = None,
    ) -> list[CalibrationDriftReceipt]:
        """Return emitted drift receipts, optionally filtered by verifier_id or tier."""
        vid_filter = (
            _validate_nonempty_str(verifier_id, "verifier_id")
            if verifier_id is not None
            else None
        )
        tier_filter = _validate_nonempty_str(tier, "tier") if tier is not None else None
        out: list[CalibrationDriftReceipt] = []
        for r in self._receipts:
            if vid_filter is not None and r.verifier_id != vid_filter:
                continue
            if tier_filter is not None and r.tier != tier_filter:
                continue
            out.append(r)
        return out

    def summary(self) -> dict[str, Any]:
        """Return a serializable summary across all tracked verifiers."""
        latest: dict[str, dict[str, Any]] = {}
        drifting: list[str] = []
        overconfident: list[str] = []
        total_samples = 0
        for vid in sorted(self._states):
            rec = self.evaluate(vid)
            latest[vid] = rec.to_dict()
            total_samples += rec.sample_count
            if rec.drift_detected:
                drifting.append(vid)
            if rec.overconfident_flag:
                overconfident.append(vid)
        return {
            "verifier_count": len(self._states),
            "total_window_samples": total_samples,
            "total_receipts": len(self._receipts),
            "drifting_verifiers": drifting,
            "overconfident_verifiers": overconfident,
            "latest_receipts": latest,
        }
