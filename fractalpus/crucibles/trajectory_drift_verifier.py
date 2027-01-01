"""Deterministic Canon Law 1 hardware-action trajectory replay & drift verifier.

Pure stdlib Python module that validates observed OS hardware-action event
trajectories against expected reference trajectories and fails closed on:
- hollowed, simulated, fallback, or bypass actions (Canon Law 1)
- event count or event type mismatches
- coordinate, timing, or duration ratio drift exceeding configured tolerances

Never imports ``fractalpus.ghost_hands`` and contains zero app-name hardcoding.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_text

__all__ = [
    "DriftTolerance",
    "TrajectoryDriftReceipt",
    "TrajectoryEvent",
    "build_reference_hardware_trajectory",
    "detect_hollowed_actions",
    "verify_trajectory_drift",
    "write_trajectory_drift_receipt",
]

_HOLLOWING_TOKENS: tuple[str, ...] = (
    "cli_bypass",
    "script_bypass",
    "synthetic",
    "simulated",
    "metrics_fallback",
    "wm_settext",
    "cdp_eval",
    "rpc_bypass",
    "osc_bypass",
    "headless_python",
    "api_download",
    "non_hardware",
    "mock_input",
    "fake_input",
    "degraded_metrics_only",
)

_HARDWARE_CHANNELS: frozenset[str] = frozenset(
    {
        "hardware_os",
        "os_hid",
        "os_input",
        "hardware_mouse",
        "hardware_keyboard",
    }
)

_NON_LIVE_PROVENANCE_TOKENS: tuple[str, ...] = (
    "synthetic",
    "simulated",
    "metrics_fallback",
    "degraded",
    "unit_test",
    "fixture",
    "fallback",
    "hollow",
    "bypass",
)


@dataclass(frozen=True)
class TrajectoryEvent:
    """Single OS hardware-action event in a replayable trajectory."""

    event_type: str
    timestamp_ms: float
    input_channel: str = "hardware_os"
    provenance: str = "live_desktop"
    x: float | None = None
    y: float | None = None
    delta_x: float | None = None
    delta_y: float | None = None
    button: str | None = None
    key: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "timestamp_ms": float(self.timestamp_ms),
            "input_channel": self.input_channel,
            "provenance": self.provenance,
            "x": self.x,
            "y": self.y,
            "delta_x": self.delta_x,
            "delta_y": self.delta_y,
            "button": self.button,
            "key": self.key,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class DriftTolerance:
    """Configurable tolerances for trajectory drift verification."""

    max_coord_drift_px: float = 2.0
    max_timing_drift_ms: float = 50.0
    max_duration_ratio_drift: float = 0.25


@dataclass(frozen=True)
class TrajectoryDriftReceipt:
    """Structured JSON-serializable receipt for trajectory drift verification."""

    ok: bool
    verdict: str
    verification_tier: str
    expected_count: int
    observed_count: int
    max_coord_drift_px: float
    max_timing_drift_ms: float
    hollowing_violations: list[dict[str, Any]]
    drift_violations: list[dict[str, Any]]
    event_deltas: list[dict[str, Any]]
    trajectory_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verdict": self.verdict,
            "verification_tier": self.verification_tier,
            "expected_count": self.expected_count,
            "observed_count": self.observed_count,
            "max_coord_drift_px": round(self.max_coord_drift_px, 4),
            "max_timing_drift_ms": round(self.max_timing_drift_ms, 4),
            "hollowing_violations": list(self.hollowing_violations),
            "drift_violations": list(self.drift_violations),
            "event_deltas": list(self.event_deltas),
            "trajectory_digest": self.trajectory_digest,
        }


def _contains_hollowing_token(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    for token in _HOLLOWING_TOKENS:
        if token in text:
            return token
    return None


def _is_non_live_provenance(provenance: str) -> bool:
    lowered = provenance.strip().lower()
    return any(token in lowered for token in _NON_LIVE_PROVENANCE_TOKENS)


def _compute_trajectory_digest(
    expected: Sequence[TrajectoryEvent],
    observed: Sequence[TrajectoryEvent],
) -> str:
    payload = {
        "expected": [ev.to_dict() for ev in expected],
        "observed": [ev.to_dict() for ev in observed],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def detect_hollowed_actions(events: Sequence[TrajectoryEvent]) -> list[dict[str, Any]]:
    """Detect Canon Law 1 hollowing/bypass/fallback violations in a trajectory."""
    violations: list[dict[str, Any]] = []
    for idx, event in enumerate(events):
        channel = (event.input_channel or "").strip().lower()
        if channel not in _HARDWARE_CHANNELS:
            violations.append(
                {
                    "index": idx,
                    "field": "input_channel",
                    "value": event.input_channel,
                    "reason": "non_hardware_input_channel",
                }
            )
        else:
            token = _contains_hollowing_token(channel)
            if token is not None:
                violations.append(
                    {
                        "index": idx,
                        "field": "input_channel",
                        "value": event.input_channel,
                        "reason": f"hollowing_token:{token}",
                    }
                )

        for field_name in ("provenance", "event_type"):
            field_val = getattr(event, field_name)
            token = _contains_hollowing_token(field_val)
            if token is not None:
                violations.append(
                    {
                        "index": idx,
                        "field": field_name,
                        "value": field_val,
                        "reason": f"hollowing_token:{token}",
                    }
                )

        for meta_key, meta_val in event.metadata.items():
            key_token = _contains_hollowing_token(meta_key)
            val_token = _contains_hollowing_token(meta_val)
            if key_token is not None:
                violations.append(
                    {
                        "index": idx,
                        "field": f"metadata.{meta_key}",
                        "value": meta_key,
                        "reason": f"hollowing_token:{key_token}",
                    }
                )
            elif val_token is not None:
                violations.append(
                    {
                        "index": idx,
                        "field": f"metadata.{meta_key}",
                        "value": meta_val,
                        "reason": f"hollowing_token:{val_token}",
                    }
                )
    return violations


def _pair_coord_drift(
    exp_a: float | None,
    exp_b: float | None,
    obs_a: float | None,
    obs_b: float | None,
) -> float:
    if exp_a is None and exp_b is None and obs_a is None and obs_b is None:
        return 0.0
    da = float(obs_a or 0.0) - float(exp_a or 0.0)
    db = float(obs_b or 0.0) - float(exp_b or 0.0)
    return math.hypot(da, db)


def verify_trajectory_drift(
    expected: Sequence[TrajectoryEvent],
    observed: Sequence[TrajectoryEvent],
    *,
    tolerance: DriftTolerance | None = None,
    source_provenance: str = "hardware_os",
) -> TrajectoryDriftReceipt:
    """Verify an observed hardware-action trajectory against an expected trajectory."""
    tol = tolerance or DriftTolerance()
    digest = _compute_trajectory_digest(expected, observed)
    hollowing_violations: list[dict[str, Any]] = []

    prov_token = _contains_hollowing_token(source_provenance)
    if prov_token is not None:
        hollowing_violations.append(
            {
                "index": -1,
                "field": "source_provenance",
                "value": source_provenance,
                "reason": f"hollowing_token:{prov_token}",
            }
        )

    for v in detect_hollowed_actions(expected):
        hollowing_violations.append({**v, "stream": "expected"})
    for v in detect_hollowed_actions(observed):
        hollowing_violations.append({**v, "stream": "observed"})

    if hollowing_violations:
        return TrajectoryDriftReceipt(
            ok=False,
            verdict="fail_hollowed",
            verification_tier="degraded_rejected",
            expected_count=len(expected),
            observed_count=len(observed),
            max_coord_drift_px=0.0,
            max_timing_drift_ms=0.0,
            hollowing_violations=hollowing_violations,
            drift_violations=[],
            event_deltas=[],
            trajectory_digest=digest,
        )

    if len(expected) != len(observed):
        return TrajectoryDriftReceipt(
            ok=False,
            verdict="fail_mismatch",
            verification_tier="degraded_rejected",
            expected_count=len(expected),
            observed_count=len(observed),
            max_coord_drift_px=0.0,
            max_timing_drift_ms=0.0,
            hollowing_violations=[],
            drift_violations=[
                {
                    "reason": "length_mismatch",
                    "expected_count": len(expected),
                    "observed_count": len(observed),
                }
            ],
            event_deltas=[],
            trajectory_digest=digest,
        )

    max_coord_drift = 0.0
    max_timing_drift = 0.0
    drift_violations: list[dict[str, Any]] = []
    event_deltas: list[dict[str, Any]] = []

    for idx, (exp, obs) in enumerate(zip(expected, observed, strict=True)):
        if exp.event_type != obs.event_type:
            return TrajectoryDriftReceipt(
                ok=False,
                verdict="fail_mismatch",
                verification_tier="degraded_rejected",
                expected_count=len(expected),
                observed_count=len(observed),
                max_coord_drift_px=max_coord_drift,
                max_timing_drift_ms=max_timing_drift,
                hollowing_violations=[],
                drift_violations=[
                    {
                        "index": idx,
                        "reason": "event_type_mismatch",
                        "expected": exp.event_type,
                        "observed": obs.event_type,
                    }
                ],
                event_deltas=event_deltas,
                trajectory_digest=digest,
            )

        pos_drift = _pair_coord_drift(exp.x, exp.y, obs.x, obs.y)
        delta_drift = _pair_coord_drift(
            exp.delta_x, exp.delta_y, obs.delta_x, obs.delta_y
        )
        coord_drift = max(pos_drift, delta_drift)
        timing_drift = abs(float(obs.timestamp_ms) - float(exp.timestamp_ms))

        max_coord_drift = max(max_coord_drift, coord_drift)
        max_timing_drift = max(max_timing_drift, timing_drift)

        event_deltas.append(
            {
                "index": idx,
                "event_type": exp.event_type,
                "coord_drift_px": round(coord_drift, 4),
                "timing_drift_ms": round(timing_drift, 4),
            }
        )

        if coord_drift > tol.max_coord_drift_px:
            drift_violations.append(
                {
                    "index": idx,
                    "event_type": exp.event_type,
                    "reason": "coord_drift_exceeded",
                    "drift_px": round(coord_drift, 4),
                    "tolerance_px": tol.max_coord_drift_px,
                }
            )
        if timing_drift > tol.max_timing_drift_ms:
            drift_violations.append(
                {
                    "index": idx,
                    "event_type": exp.event_type,
                    "reason": "timing_drift_exceeded",
                    "drift_ms": round(timing_drift, 4),
                    "tolerance_ms": tol.max_timing_drift_ms,
                }
            )

    if len(expected) >= 2:
        exp_duration = float(expected[-1].timestamp_ms) - float(expected[0].timestamp_ms)
        obs_duration = float(observed[-1].timestamp_ms) - float(observed[0].timestamp_ms)
        if exp_duration > 0.0:
            ratio_drift = abs(obs_duration - exp_duration) / exp_duration
            if ratio_drift > tol.max_duration_ratio_drift:
                drift_violations.append(
                    {
                        "index": -1,
                        "reason": "duration_ratio_drift_exceeded",
                        "expected_duration_ms": round(exp_duration, 4),
                        "observed_duration_ms": round(obs_duration, 4),
                        "ratio_drift": round(ratio_drift, 4),
                        "tolerance_ratio": tol.max_duration_ratio_drift,
                    }
                )

    if drift_violations:
        return TrajectoryDriftReceipt(
            ok=False,
            verdict="fail_drift",
            verification_tier="degraded_rejected",
            expected_count=len(expected),
            observed_count=len(observed),
            max_coord_drift_px=max_coord_drift,
            max_timing_drift_ms=max_timing_drift,
            hollowing_violations=[],
            drift_violations=drift_violations,
            event_deltas=event_deltas,
            trajectory_digest=digest,
        )

    tier = "unit_verified" if _is_non_live_provenance(source_provenance) else "live_verified"
    return TrajectoryDriftReceipt(
        ok=True,
        verdict="pass",
        verification_tier=tier,
        expected_count=len(expected),
        observed_count=len(observed),
        max_coord_drift_px=max_coord_drift,
        max_timing_drift_ms=max_timing_drift,
        hollowing_violations=[],
        drift_violations=[],
        event_deltas=event_deltas,
        trajectory_digest=digest,
    )


def build_reference_hardware_trajectory(
    width: int,
    height: int,
    *,
    provenance: str = "live_desktop",
) -> list[TrajectoryEvent]:
    """Build a deterministic hardware-action trajectory scaled to frame dimensions."""
    w = max(1, int(width))
    h = max(1, int(height))
    cx = float(w) / 2.0
    cy = float(h) / 2.0
    return [
        TrajectoryEvent(
            event_type="mouse_move",
            timestamp_ms=0.0,
            input_channel="hardware_os",
            provenance=provenance,
            x=round(cx * 0.5, 2),
            y=round(cy * 0.5, 2),
        ),
        TrajectoryEvent(
            event_type="mouse_down",
            timestamp_ms=40.0,
            input_channel="hardware_os",
            provenance=provenance,
            x=round(cx, 2),
            y=round(cy, 2),
            button="left",
        ),
        TrajectoryEvent(
            event_type="mouse_up",
            timestamp_ms=90.0,
            input_channel="hardware_os",
            provenance=provenance,
            x=round(cx, 2),
            y=round(cy, 2),
            button="left",
        ),
        TrajectoryEvent(
            event_type="scroll",
            timestamp_ms=140.0,
            input_channel="hardware_os",
            provenance=provenance,
            delta_x=0.0,
            delta_y=-120.0,
        ),
        TrajectoryEvent(
            event_type="key_press",
            timestamp_ms=200.0,
            input_channel="hardware_os",
            provenance=provenance,
            key="enter",
        ),
    ]


def write_trajectory_drift_receipt(
    receipt: TrajectoryDriftReceipt,
    output_path: str | Path,
) -> Path:
    """Persist a trajectory drift receipt atomically as formatted JSON."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out, json.dumps(receipt.to_dict(), indent=2) + "\n")
    return out
