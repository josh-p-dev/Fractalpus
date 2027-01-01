"""OS Hardware Input Trajectory Smoothness & Provenance Verifier (BE-1, Issue #8157).

Pure Python 3.11+ standard-library verifier enforcing Canon Law 1:
- Validates continuous OS hardware pointer/keystroke velocity profiles.
- Rejects instantaneous synthetic teleportation, non-monotonic timestamps,
  excessive velocity spikes, and zero-interval synthetic keystroke bursts.
- Rejects hollowing or non-hardware input provenance fail-closed.
- Writes atomic JSON verification receipts via :func:`fractalpus.fs_atomic.atomic_write_json`.
- Preserves the Honesty Ladder (``unit_verified`` vs ``live_verified``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "ALLOWED_HARDWARE_PROVENANCES",
    "ALLOWED_HONESTY_LEVELS",
    "BANNED_PROVENANCE_PATTERNS",
    "VERIFIER_SCHEMA_VERSION",
    "TrajectorySample",
    "TrajectoryThresholds",
    "TrajectoryVerificationReceipt",
    "TrajectoryViolation",
    "verify_trajectory_smoothness",
    "write_trajectory_receipt",
]

VERIFIER_SCHEMA_VERSION: str = "1.0"

ALLOWED_HONESTY_LEVELS: frozenset[str] = frozenset({"unit_verified", "live_verified"})

ALLOWED_HARDWARE_PROVENANCES: frozenset[str] = frozenset(
    {
        "sendinput",
        "os_hardware",
        "hid",
        "evdev",
        "cgevent_hid",
        "iokit_hid",
        "uinput",
    }
)

BANNED_PROVENANCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bpy", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("runtime_evaluate", re.compile(r"\bruntime\.evaluate\b", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("headless_background", re.compile(r"\b--background\b|\bheadless\b", re.IGNORECASE)),
    ("render_project", re.compile(r"\brenderproject\b", re.IGNORECASE)),
    ("curl", re.compile(r"\bcurl\b", re.IGNORECASE)),
    ("urllib", re.compile(r"\burllib\b", re.IGNORECASE)),
    ("cdp_inject", re.compile(r"\bcdp\b|\bjs[_-]?inject\b|\bdom[_-]?inject\b", re.IGNORECASE)),
    ("synthetic_teleport", re.compile(r"\bteleport\b|\bsynthetic[_-]?jump\b", re.IGNORECASE)),
    ("private_osc_rpc_bypass", re.compile(r"\b(?:osc|rpc)[_-]?(?:bypass|inject|driver)\b", re.IGNORECASE)),
    ("accessibility_write", re.compile(r"\b(?:uia|ax)[_-]?write\b", re.IGNORECASE)),
)


@dataclass(frozen=True)
class TrajectorySample:
    """Single timestamped OS hardware input sample."""

    t_s: float
    kind: str
    x: float = 0.0
    y: float = 0.0
    key: str = ""
    provenance: str = "sendinput"
    event_id: str = ""


@dataclass(frozen=True)
class TrajectoryThresholds:
    """Physics thresholds for verifying continuous hardware trajectories."""

    min_samples: int = 2
    max_pointer_velocity_px_per_s: float = 12000.0
    max_pointer_teleport_px: float = 400.0
    teleport_dt_s: float = 0.005
    min_keystroke_interval_s: float = 0.002


@dataclass(frozen=True)
class TrajectoryViolation:
    """Structured violation emitted when a trajectory fails smoothness or provenance checks."""

    code: str
    message: str
    sample_index: int = -1

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "sample_index": self.sample_index,
        }


@dataclass(frozen=True)
class TrajectoryVerificationReceipt:
    """Immutable receipt produced by :func:`verify_trajectory_smoothness`."""

    schema_version: str
    ok: bool
    honesty_level: str
    sample_count: int
    pointer_sample_count: int
    keystroke_sample_count: int
    max_pointer_velocity_px_per_s: float
    max_pointer_step_px: float
    min_keystroke_interval_s: float | None
    violations: tuple[TrajectoryViolation, ...]
    provenance_summary: tuple[str, ...]
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "honesty_level": self.honesty_level,
            "sample_count": self.sample_count,
            "pointer_sample_count": self.pointer_sample_count,
            "keystroke_sample_count": self.keystroke_sample_count,
            "max_pointer_velocity_px_per_s": round(self.max_pointer_velocity_px_per_s, 3),
            "max_pointer_step_px": round(self.max_pointer_step_px, 3),
            "min_keystroke_interval_s": (
                round(self.min_keystroke_interval_s, 6)
                if self.min_keystroke_interval_s is not None
                else None
            ),
            "violations": [v.to_dict() for v in self.violations],
            "provenance_summary": list(self.provenance_summary),
            "verified_at_utc": self.verified_at_utc,
        }


def _coerce_sample(raw: TrajectorySample | Mapping[str, Any], index: int) -> tuple[TrajectorySample | None, TrajectoryViolation | None]:
    if isinstance(raw, TrajectorySample):
        sample = raw
    elif isinstance(raw, Mapping):
        try:
            sample = TrajectorySample(
                t_s=float(raw["t_s"]),
                kind=str(raw.get("kind", "")),
                x=float(raw.get("x", 0.0)),
                y=float(raw.get("y", 0.0)),
                key=str(raw.get("key", "")),
                provenance=str(raw.get("provenance", "")),
                event_id=str(raw.get("event_id", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            return None, TrajectoryViolation(
                code="malformed_sample",
                message=f"Sample {index} could not be parsed: {exc}",
                sample_index=index,
            )
    else:
        return None, TrajectoryViolation(
            code="malformed_sample",
            message=f"Sample {index} must be a TrajectorySample or mapping.",
            sample_index=index,
        )

    if not math.isfinite(sample.t_s) or not math.isfinite(sample.x) or not math.isfinite(sample.y):
        return None, TrajectoryViolation(
            code="non_finite_value",
            message=f"Sample {index} contains non-finite timestamp or coordinate.",
            sample_index=index,
        )

    return sample, None


def _check_provenance(provenance: str, index: int) -> list[TrajectoryViolation]:
    normalized = provenance.strip().lower()
    violations: list[TrajectoryViolation] = []
    if not normalized:
        violations.append(
            TrajectoryViolation(
                code="missing_provenance",
                message=f"Sample {index} is missing hardware provenance.",
                sample_index=index,
            )
        )
        return violations

    for rule_name, pattern in BANNED_PROVENANCE_PATTERNS:
        if pattern.search(normalized):
            violations.append(
                TrajectoryViolation(
                    code=f"banned_provenance:{rule_name}",
                    message=f"Sample {index} provenance '{normalized}' matched banned pattern '{rule_name}'.",
                    sample_index=index,
                )
            )
            return violations

    if normalized not in ALLOWED_HARDWARE_PROVENANCES:
        violations.append(
            TrajectoryViolation(
                code="untrusted_provenance",
                message=f"Sample {index} provenance '{normalized}' is not in allowed OS hardware provenances.",
                sample_index=index,
            )
        )
    return violations


def write_trajectory_receipt(receipt: TrajectoryVerificationReceipt, path: Path | str) -> Path:
    """Persist a :class:`TrajectoryVerificationReceipt` atomically as JSON."""
    target = Path(path)
    atomic_write_json(target, receipt.to_dict())
    return target


def verify_trajectory_smoothness(
    samples: Sequence[TrajectorySample | Mapping[str, Any]],
    *,
    thresholds: TrajectoryThresholds | None = None,
    honesty_level: str = "unit_verified",
    receipt_path: Path | str | None = None,
) -> TrajectoryVerificationReceipt:
    """Verify smoothness and OS hardware provenance of an input trajectory.

    Fails closed on empty/malformed traces, non-hardware provenance, non-monotonic
    timestamps, instantaneous teleportation, excessive pointer velocity, and
    synthetic zero-interval keystroke bursts.
    """
    cfg = thresholds or TrajectoryThresholds()
    resolved_honesty = honesty_level if honesty_level in ALLOWED_HONESTY_LEVELS else "unit_verified"
    violations: list[TrajectoryViolation] = []
    provenances: list[str] = []

    if not samples or len(samples) < cfg.min_samples:
        violations.append(
            TrajectoryViolation(
                code="empty_or_insufficient_trace",
                message=f"Trace must contain at least {cfg.min_samples} sample(s); got {len(samples)}.",
                sample_index=-1,
            )
        )
        receipt = TrajectoryVerificationReceipt(
            schema_version=VERIFIER_SCHEMA_VERSION,
            ok=False,
            honesty_level=resolved_honesty,
            sample_count=len(samples),
            pointer_sample_count=0,
            keystroke_sample_count=0,
            max_pointer_velocity_px_per_s=0.0,
            max_pointer_step_px=0.0,
            min_keystroke_interval_s=None,
            violations=tuple(violations),
            provenance_summary=(),
            verified_at_utc=datetime.now(timezone.utc).isoformat(),
        )
        if receipt_path is not None:
            write_trajectory_receipt(receipt, receipt_path)
        return receipt

    pointer_count = 0
    keystroke_count = 0
    max_velocity = 0.0
    max_step = 0.0
    min_key_interval: float | None = None

    prev_sample: TrajectorySample | None = None
    prev_pointer: TrajectorySample | None = None
    prev_key: TrajectorySample | None = None

    for idx, raw in enumerate(samples):
        sample, parse_err = _coerce_sample(raw, idx)
        if parse_err is not None or sample is None:
            if parse_err is not None:
                violations.append(parse_err)
            continue

        norm_prov = sample.provenance.strip().lower()
        if norm_prov and norm_prov not in provenances:
            provenances.append(norm_prov)
        violations.extend(_check_provenance(sample.provenance, idx))

        if prev_sample is not None and sample.t_s < prev_sample.t_s:
            violations.append(
                TrajectoryViolation(
                    code="non_monotonic_timestamp",
                    message=f"Sample {idx} timestamp {sample.t_s} precedes previous {prev_sample.t_s}.",
                    sample_index=idx,
                )
            )

        norm_kind = sample.kind.strip().lower()
        if norm_kind in {"pointer", "mouse_move", "mouse_drag", "mouse_click", "mouse_down", "mouse_up"}:
            pointer_count += 1
            if prev_pointer is not None:
                dt = sample.t_s - prev_pointer.t_s
                dist = math.hypot(sample.x - prev_pointer.x, sample.y - prev_pointer.y)
                max_step = max(max_step, dist)
                if dt <= 0.0:
                    if dist > 0.0:
                        violations.append(
                            TrajectoryViolation(
                                code="instantaneous_teleport",
                                message=f"Pointer moved {dist:.2f}px in dt={dt:.6f}s at sample {idx}.",
                                sample_index=idx,
                            )
                        )
                else:
                    velocity = dist / dt
                    max_velocity = max(max_velocity, velocity)
                    if dist >= cfg.max_pointer_teleport_px and dt <= cfg.teleport_dt_s:
                        violations.append(
                            TrajectoryViolation(
                                code="instantaneous_teleport",
                                message=(
                                    f"Pointer jumped {dist:.2f}px in dt={dt:.6f}s "
                                    f"(>= {cfg.max_pointer_teleport_px}px within {cfg.teleport_dt_s}s)."
                                ),
                                sample_index=idx,
                            )
                        )
                    elif velocity > cfg.max_pointer_velocity_px_per_s:
                        violations.append(
                            TrajectoryViolation(
                                code="velocity_exceeded",
                                message=(
                                    f"Pointer velocity {velocity:.1f}px/s exceeds "
                                    f"{cfg.max_pointer_velocity_px_per_s:.1f}px/s at sample {idx}."
                                ),
                                sample_index=idx,
                            )
                        )
            prev_pointer = sample
        elif norm_kind in {"keystroke", "key_press", "key_down", "key_up", "key_chord", "scancode"}:
            keystroke_count += 1
            if prev_key is not None:
                dt = sample.t_s - prev_key.t_s
                if min_key_interval is None or dt < min_key_interval:
                    min_key_interval = dt
                if dt < cfg.min_keystroke_interval_s:
                    violations.append(
                        TrajectoryViolation(
                            code="synthetic_keystroke_burst",
                            message=(
                                f"Keystroke interval dt={dt:.6f}s is below minimum "
                                f"{cfg.min_keystroke_interval_s:.6f}s at sample {idx}."
                            ),
                            sample_index=idx,
                        )
                    )
            prev_key = sample
        else:
            violations.append(
                TrajectoryViolation(
                    code="unknown_input_kind",
                    message=f"Sample {idx} has unrecognized kind '{norm_kind or 'empty'}'.",
                    sample_index=idx,
                )
            )

        prev_sample = sample

    receipt = TrajectoryVerificationReceipt(
        schema_version=VERIFIER_SCHEMA_VERSION,
        ok=len(violations) == 0,
        honesty_level=resolved_honesty,
        sample_count=len(samples),
        pointer_sample_count=pointer_count,
        keystroke_sample_count=keystroke_count,
        max_pointer_velocity_px_per_s=max_velocity,
        max_pointer_step_px=max_step,
        min_keystroke_interval_s=min_key_interval,
        violations=tuple(violations),
        provenance_summary=tuple(provenances),
        verified_at_utc=datetime.now(timezone.utc).isoformat(),
    )
    if receipt_path is not None:
        write_trajectory_receipt(receipt, receipt_path)
    return receipt
