"""Adaptive perceptual freshness decay calibrator driven by dirty-tile churn rates.

Derives perceptual tile freshness half-lives (and optional pixel decay sensitivity)
continuously and smoothly from observed dirty-tile churn rates using hyperbolic
scaling bounded solely by IEEE-754 positive-normal numerical stability.
"""

from __future__ import annotations

import math
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

_MIN_POSITIVE_NORMAL = sys.float_info.min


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


def _validate_ema_alpha(alpha: float) -> float:
    """Validate that ``ema_alpha`` is a finite float in ``(0.0, 1.0]``."""
    numeric = _validate_finite_positive_float("ema_alpha", alpha)
    if numeric > 1.0:
        raise ValueError(f"ema_alpha must be in (0.0, 1.0], got {alpha!r}")
    return numeric


def _validate_optional_non_negative_int(name: str, value: int | None) -> int | None:
    """Validate an optional non-negative integer count (fail-closed)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-negative int or None, got {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return value


def compute_calibrated_half_life(
    baseline_half_life_seconds: float,
    dirty_tile_churn_rate: float,
    *,
    sensitivity: float = 1.0,
) -> float:
    """Compute a smoothly calibrated half-life using continuous hyperbolic scaling.

    Formula:
        ``half_life = baseline_half_life_seconds / (1.0 + sensitivity * dirty_tile_churn_rate)``

    At zero churn, returns ``baseline_half_life_seconds`` exactly. Higher churn
    strictly decreases the half-life without arbitrary static clamps, floored
    only at ``sys.float_info.min`` for IEEE-754 positive-normal stability.
    """
    baseline = _validate_finite_positive_float(
        "baseline_half_life_seconds", baseline_half_life_seconds
    )
    churn = _validate_finite_non_negative_float(
        "dirty_tile_churn_rate", dirty_tile_churn_rate
    )
    sens = _validate_finite_non_negative_float("sensitivity", sensitivity)
    denominator = 1.0 + sens * churn
    if not math.isfinite(denominator):
        return _MIN_POSITIVE_NORMAL
    scaled = baseline / denominator
    if not math.isfinite(scaled) or scaled < _MIN_POSITIVE_NORMAL:
        return _MIN_POSITIVE_NORMAL
    return scaled


def compute_calibrated_pixel_decay_rate(
    baseline_pixel_decay_rate: float,
    dirty_tile_churn_rate: float,
    *,
    sensitivity: float = 1.0,
) -> float:
    """Compute a smoothly scaled pixel decay rate from dirty-tile churn.

    Formula:
        ``rate = baseline_pixel_decay_rate * (1.0 + sensitivity * log1p(dirty_tile_churn_rate))``
    """
    baseline = _validate_finite_non_negative_float(
        "baseline_pixel_decay_rate", baseline_pixel_decay_rate
    )
    churn = _validate_finite_non_negative_float(
        "dirty_tile_churn_rate", dirty_tile_churn_rate
    )
    sens = _validate_finite_non_negative_float("sensitivity", sensitivity)
    return baseline * (1.0 + sens * math.log1p(churn))


@dataclass(frozen=True)
class ChurnObservation:
    """Immutable timestamped observation of dirty-tile churn rate."""

    dirty_tile_churn_rate: float
    observed_at: float
    dirty_tiles: int | None = None
    total_tiles: int | None = None
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "dirty_tile_churn_rate",
            _validate_finite_non_negative_float(
                "dirty_tile_churn_rate", self.dirty_tile_churn_rate
            ),
        )
        object.__setattr__(
            self,
            "observed_at",
            _validate_finite_non_negative_float("observed_at", self.observed_at),
        )
        object.__setattr__(
            self,
            "dirty_tiles",
            _validate_optional_non_negative_int("dirty_tiles", self.dirty_tiles),
        )
        object.__setattr__(
            self,
            "total_tiles",
            _validate_optional_non_negative_int("total_tiles", self.total_tiles),
        )
        if (
            self.dirty_tiles is not None
            and self.total_tiles is not None
            and self.dirty_tiles > self.total_tiles
        ):
            raise ValueError(
                f"dirty_tiles ({self.dirty_tiles}) cannot exceed total_tiles ({self.total_tiles})"
            )
        object.__setattr__(self, "label", str(self.label))

    def to_dict(self) -> dict[str, Any]:
        """Serialize this observation to a JSON-safe dictionary."""
        return {
            "dirty_tile_churn_rate": self.dirty_tile_churn_rate,
            "observed_at": self.observed_at,
            "dirty_tiles": self.dirty_tiles,
            "total_tiles": self.total_tiles,
            "label": self.label,
        }


@dataclass(frozen=True)
class DecayCalibrationReceipt:
    """Immutable snapshot receipt of a freshness decay calibration state."""

    baseline_half_life_seconds: float
    calibrated_half_life_seconds: float
    observed_churn_rate: float
    ema_churn_rate: float
    sensitivity: float
    sample_count: int
    scale_factor: float
    observed_at: float
    baseline_pixel_decay_rate: float | None = None
    calibrated_pixel_decay_rate: float | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-safe dictionary."""
        return {
            "baseline_half_life_seconds": self.baseline_half_life_seconds,
            "calibrated_half_life_seconds": self.calibrated_half_life_seconds,
            "observed_churn_rate": self.observed_churn_rate,
            "ema_churn_rate": self.ema_churn_rate,
            "sensitivity": self.sensitivity,
            "sample_count": self.sample_count,
            "scale_factor": self.scale_factor,
            "observed_at": self.observed_at,
            "baseline_pixel_decay_rate": self.baseline_pixel_decay_rate,
            "calibrated_pixel_decay_rate": self.calibrated_pixel_decay_rate,
            "reason": self.reason,
        }


class AdaptiveDecayCalibrator:
    """Thread-safe calibrator adapting freshness half-life to dirty-tile churn.

    Maintains an exponential moving average (EMA) over observed dirty-tile churn
    rates and optional time-windowed observation history. Returning to calm
    churn smoothly relaxes the calibrated half-life back toward baseline.
    """

    def __init__(
        self,
        baseline_half_life_seconds: float = 30.0,
        *,
        sensitivity: float = 1.0,
        ema_alpha: float = 0.35,
        baseline_pixel_decay_rate: float | None = None,
        window_seconds: float | None = None,
    ) -> None:
        self._baseline_half_life = _validate_finite_positive_float(
            "baseline_half_life_seconds", baseline_half_life_seconds
        )
        self._sensitivity = _validate_finite_non_negative_float(
            "sensitivity", sensitivity
        )
        self._ema_alpha = _validate_ema_alpha(ema_alpha)
        self._baseline_pixel_decay_rate = (
            None
            if baseline_pixel_decay_rate is None
            else _validate_finite_non_negative_float(
                "baseline_pixel_decay_rate", baseline_pixel_decay_rate
            )
        )
        self._window_seconds = (
            None
            if window_seconds is None
            else _validate_finite_positive_float("window_seconds", window_seconds)
        )
        self._lock = threading.RLock()
        self._observations: deque[ChurnObservation] = deque()
        self._ema_churn: float = 0.0
        self._last_churn: float = 0.0
        self._last_observed_at: float = 0.0
        self._sample_count: int = 0

    def _build_receipt_unlocked(self, reason: str) -> DecayCalibrationReceipt:
        calibrated_half_life = compute_calibrated_half_life(
            self._baseline_half_life,
            self._ema_churn,
            sensitivity=self._sensitivity,
        )
        scale_factor = calibrated_half_life / self._baseline_half_life
        calibrated_pixel = (
            None
            if self._baseline_pixel_decay_rate is None
            else compute_calibrated_pixel_decay_rate(
                self._baseline_pixel_decay_rate,
                self._ema_churn,
                sensitivity=self._sensitivity,
            )
        )
        return DecayCalibrationReceipt(
            baseline_half_life_seconds=self._baseline_half_life,
            calibrated_half_life_seconds=calibrated_half_life,
            observed_churn_rate=self._last_churn,
            ema_churn_rate=self._ema_churn,
            sensitivity=self._sensitivity,
            sample_count=self._sample_count,
            scale_factor=scale_factor,
            observed_at=self._last_observed_at,
            baseline_pixel_decay_rate=self._baseline_pixel_decay_rate,
            calibrated_pixel_decay_rate=calibrated_pixel,
            reason=reason,
        )

    def _prune_window_unlocked(self, now_ts: float) -> None:
        if self._window_seconds is None:
            return
        cutoff = now_ts - self._window_seconds
        while self._observations and self._observations[0].observed_at < cutoff:
            self._observations.popleft()

    def observe(
        self,
        dirty_tile_churn_rate: float,
        *,
        observed_at: float | None = None,
        dirty_tiles: int | None = None,
        total_tiles: int | None = None,
        label: str = "",
    ) -> DecayCalibrationReceipt:
        """Record a dirty-tile churn observation and return the updated receipt."""
        ts = time.monotonic() if observed_at is None else observed_at
        obs = ChurnObservation(
            dirty_tile_churn_rate=dirty_tile_churn_rate,
            observed_at=ts,
            dirty_tiles=dirty_tiles,
            total_tiles=total_tiles,
            label=label,
        )
        with self._lock:
            self._observations.append(obs)
            self._prune_window_unlocked(obs.observed_at)
            if self._sample_count == 0:
                self._ema_churn = obs.dirty_tile_churn_rate
            else:
                self._ema_churn = (
                    self._ema_alpha * obs.dirty_tile_churn_rate
                    + (1.0 - self._ema_alpha) * self._ema_churn
                )
            self._last_churn = obs.dirty_tile_churn_rate
            self._last_observed_at = obs.observed_at
            self._sample_count += 1
            reason = "churn_observed" if obs.dirty_tile_churn_rate > 0.0 else "calm_observed"
            return self._build_receipt_unlocked(reason)

    def current_receipt(self) -> DecayCalibrationReceipt:
        """Return an immutable snapshot receipt of the current calibration state."""
        with self._lock:
            reason = "baseline" if self._sample_count == 0 else "calibrated"
            return self._build_receipt_unlocked(reason)

    def current_half_life(self) -> float:
        """Return the currently calibrated perceptual freshness half-life in seconds."""
        with self._lock:
            return compute_calibrated_half_life(
                self._baseline_half_life,
                self._ema_churn,
                sensitivity=self._sensitivity,
            )

    def observations(self) -> list[ChurnObservation]:
        """Return a copy of the currently retained churn observations."""
        with self._lock:
            return list(self._observations)

    def reset(self) -> None:
        """Reset all observations and return calibration state to baseline."""
        with self._lock:
            self._observations.clear()
            self._ema_churn = 0.0
            self._last_churn = 0.0
            self._last_observed_at = 0.0
            self._sample_count = 0

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot of calibrator configuration and state."""
        with self._lock:
            receipt = self._build_receipt_unlocked(
                "baseline" if self._sample_count == 0 else "calibrated"
            )
            return {
                "receipt": receipt.to_dict(),
                "ema_alpha": self._ema_alpha,
                "window_seconds": self._window_seconds,
                "retained_observations": len(self._observations),
            }
