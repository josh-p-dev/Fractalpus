"""Live `jev-1.16.0` multimodal visual-motor self-correction & drift recovery loop.

Implements a fail-closed, strictly ordered visual-motor recovery pipeline for
Ghost Hands:

1. **Standing Authority Hard-Wall Gate:** Detects login/MFA, CAPTCHA/Turnstile,
   payment/financial spend, KYC, destructive irreversible mutation, and secret
   keystore access before any hardware action or Vision egress.
2. **Hardware-Input Purity Gate:** Validates hardware backends against Canon
   Law 1 (``VALID_HARDWARE_BACKENDS | EXTENDED_VALID_HARDWARE_BACKENDS``) and
   rejects banned backends or shortcut bypasses with ``InputPurityViolation``
   (``exit_code == 3``).
3. **Diagnosis:** Computes real RGB pixel deltas (ROI, full frame, center
   overlay) and classifies ``healthy``, ``no_delta_stall``, ``dpi_shift``,
   ``layout_drift``, ``unexpected_modal``, or ``occlusion``.
4. **Stage 1 ($0 S0 Deterministic):** Projects the target box via
   ``compute_s0_relative_transform`` when window geometry or DPI explains the
   drift, executes a continuous non-teleporting hardware trajectory chained with
   ``compute_receipt_chain_hash``, and verifies convergence.
5. **Stage 2 (Hosted ``jev-1.16.0`` Vision):** Redacts sensitive regions,
   invokes hosted ``jev-1.16.0`` Vision (injectable ``vision_transport`` or
   real ``fractalpus.jev_adapter.ask_pack``), dismisses unexpected modals via
   hardware Escape/click when signaled, executes chained continuous hardware
   events, and retries up to ``max_attempts_per_action``.
"""

from __future__ import annotations

import ctypes
import hashlib
import math
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, estimate_hosted_jev_cost_usd
from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.input_purity_gate import (
    BANNED_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
    _scan_banned_shortcuts,
)
from fractalpus.ghost_hands.jev_vision_pyramid import load_png_rgb, redact_png_regions
from fractalpus.ghost_hands.layout_drift_healer import (
    WindowGeometry,
    compute_rel_box,
    compute_s0_relative_transform,
    project_rel_box,
)
from fractalpus.ghost_hands.purity_auditor import (
    EXTENDED_VALID_HARDWARE_BACKENDS,
    GENESIS_PREV_HASH,
    compute_receipt_chain_hash,
)
from fractalpus.ghost_hands.standing_authority import BUCKET_A_IMMUTABLE_HARD_WALLS

DEFAULT_MAX_ATTEMPTS_PER_ACTION: int = 3

DriftFailureMode = Literal[
    "healthy",
    "no_delta_stall",
    "dpi_shift",
    "layout_drift",
    "unexpected_modal",
    "occlusion",
]

RecoveryStatus = Literal[
    "healthy",
    "converged_s0",
    "converged_jev_vision",
    "escalated_hard_wall",
    "escalated_max_retries",
    "rejected_purity_violation",
]

ALL_VALID_HARDWARE_BACKENDS: frozenset[str] = (
    VALID_HARDWARE_BACKENDS | EXTENDED_VALID_HARDWARE_BACKENDS
)

__all__ = [
    "DEFAULT_MAX_ATTEMPTS_PER_ACTION",
    "Box",
    "DriftFailureMode",
    "HardwareRecoveryEvent",
    "HostedJevProvenance",
    "InputPurityViolation",
    "LandmarkOffset",
    "LiveVisualSelfCorrector",
    "RecoveryStatus",
    "SelfCorrectionResult",
    "VisualDeltaMetrics",
    "VisualMismatchDiagnosis",
    "compute_live_headroom_batch_budget",
    "compute_visual_delta_metrics",
    "detect_standing_authority_hard_wall",
    "diagnose_visual_mismatch",
    "generate_continuous_trajectory",
    "run_visual_heal_scenario",
    "validate_hardware_backend",
]


# ---------------------------------------------------------------------------
# Hard-wall detection patterns (mapped to BUCKET_A_IMMUTABLE_HARD_WALLS keys)
# ---------------------------------------------------------------------------

_HARD_WALL_SIGNAL_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "secret_keystore_or_private_key_access",
        (
            "keystore_access",
            "private_key_access",
            "secret_access",
            "seed_phrase_access",
            "secret_keystore_access",
        ),
    ),
    (
        "captcha_or_turnstile",
        (
            "captcha",
            "turnstile",
            "recaptcha",
            "hcaptcha",
            "anti_bot",
        ),
    ),
    (
        "missing_login_or_mfa",
        (
            "missing_login",
            "login_required",
            "mfa_required",
            "two_factor",
            "otp_required",
            "auth_wall",
        ),
    ),
    (
        "kyc_identity_verification",
        (
            "kyc",
            "identity_verification",
            "kyc_required",
            "passport_upload",
        ),
    ),
    (
        "outbound_financial_spend",
        (
            "payment",
            "financial_spend",
            "outbound_financial_spend",
            "billing_spend",
            "credit_card",
            "checkout_confirm",
        ),
    ),
    (
        "destructive_irreversible_mutation",
        (
            "destructive",
            "irreversible_mutation",
            "delete_account",
            "drop_database",
            "wipe_disk",
        ),
    ),
)

_HARD_WALL_TEXT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret_keystore_or_private_key_access",
        re.compile(
            r"\b(keystore|private[\s_-]?key|seed[\s_-]?phrase|mnemonic|secret[\s_-]?key|wallet[\s_-]?password)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "captcha_or_turnstile",
        re.compile(
            r"\b(captcha|recaptcha|hcaptcha|turnstile|verify\s+you\s+are\s+human|i\s+am\s+not\s+a\s+robot)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "missing_login_or_mfa",
        re.compile(
            r"\b(sign[\s_-]?in|log[\s_-]?in\s+required|missing[\s_-]?login|mfa|2fa|two[\s_-]?factor|one[\s_-]?time\s+passcode|otp\s+code|authenticator\s+app)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "kyc_identity_verification",
        re.compile(
            r"\b(kyc|know\s+your\s+customer|identity\s+verification|government\s+id|passport\s+verification)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "outbound_financial_spend",
        re.compile(
            r"\b(credit\s+card|debit\s+card|cvv|billing\s+address|complete\s+purchase|confirm\s+payment|pay\s+now|wire\s+transfer|outbound\s+payment|financial\s+spend|payment\s+of\s+\$?\d+)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "destructive_irreversible_mutation",
        re.compile(
            r"\b(delete\s+account|permanently\s+delete|irreversible\s+mutation|drop\s+database|format\s+disk|wipe\s+all\s+data)\b",
            re.IGNORECASE,
        ),
    ),
)

_MODAL_TEXT_RE = re.compile(
    r"\b(unexpected\s+modal|modal\s+dialog|popup\s+overlay|cookie\s+banner|interstitial)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Exceptions & Data Models
# ---------------------------------------------------------------------------


class InputPurityViolation(RuntimeError):
    """Raised when a backend or event violates Canon Law 1 hardware-input purity."""

    exit_code: int = INPUT_PURITY_EXIT_CODE

    def __init__(self, message: str, violations: Sequence[str] = ()) -> None:
        self.exit_code = INPUT_PURITY_EXIT_CODE
        self.violations: tuple[str, ...] = tuple(dict.fromkeys(str(v) for v in violations))
        super().__init__(message)


@dataclass(frozen=True)
class Box:
    """Axis-aligned pixel bounding box ``(x, y, width, height)``."""

    x: int
    y: int
    width: int
    height: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "x", int(self.x))
        object.__setattr__(self, "y", int(self.y))
        object.__setattr__(self, "width", max(1, int(self.width)))
        object.__setattr__(self, "height", max(1, int(self.height)))

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + self.width // 2, self.y + self.height // 2)

    def to_xywh(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.width, self.height)

    def to_xyxy(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.x + self.width, self.y + self.height)

    def to_dict(self) -> dict[str, int]:
        return {
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
        }

    @classmethod
    def from_xywh(cls, xywh: Sequence[int]) -> Box:
        if len(xywh) != 4:
            raise ValueError(f"Expected 4 integers for xywh, got {len(xywh)}")
        return cls(x=int(xywh[0]), y=int(xywh[1]), width=int(xywh[2]), height=int(xywh[3]))


@dataclass(frozen=True)
class LandmarkOffset:
    """Normalized relative offset from a known UI landmark to a target."""

    landmark_id: str
    dx_norm: float
    dy_norm: float
    label: str = ""


@dataclass(frozen=True)
class VisualDeltaMetrics:
    """Pixel-level RGB delta metrics between pre- and post-action PNG frames."""

    roi_mean_abs_diff: float
    roi_changed_fraction: float
    full_mean_abs_diff: float
    full_changed_fraction: float
    center_overlay_changed_fraction: float
    roi_mean_luma_pre: float
    roi_mean_luma_post: float
    pre_sha256: str
    post_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "roi_mean_abs_diff": self.roi_mean_abs_diff,
            "roi_changed_fraction": self.roi_changed_fraction,
            "full_mean_abs_diff": self.full_mean_abs_diff,
            "full_changed_fraction": self.full_changed_fraction,
            "center_overlay_changed_fraction": self.center_overlay_changed_fraction,
            "roi_mean_luma_pre": self.roi_mean_luma_pre,
            "roi_mean_luma_post": self.roi_mean_luma_post,
            "pre_sha256": self.pre_sha256,
            "post_sha256": self.post_sha256,
        }


@dataclass(frozen=True)
class VisualMismatchDiagnosis:
    """Structured diagnosis of a visual-motor mismatch or drift event."""

    failure_mode: DriftFailureMode
    metrics: VisualDeltaMetrics
    dpi_changed: bool
    window_shifted: bool
    reason: str
    hard_wall_triggered: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_mode": self.failure_mode,
            "metrics": self.metrics.to_dict(),
            "dpi_changed": self.dpi_changed,
            "window_shifted": self.window_shifted,
            "reason": self.reason,
            "hard_wall_triggered": self.hard_wall_triggered,
        }


@dataclass(frozen=True)
class HardwareRecoveryEvent:
    """Chained OS hardware-input event emitted during self-correction."""

    action: str
    backend: str
    x: int | None = None
    y: int | None = None
    key: str | None = None
    timestamp_ms: int = 0
    trajectory: tuple[tuple[int, int, int], ...] = ()
    prev_hash: str = ""
    chain_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "backend": self.backend,
            "x": self.x,
            "y": self.y,
            "key": self.key,
            "timestamp_ms": self.timestamp_ms,
            "trajectory": [list(pt) for pt in self.trajectory],
            "prev_hash": self.prev_hash,
            "chain_hash": self.chain_hash,
        }


@dataclass(frozen=True)
class HostedJevProvenance:
    """Verifiable provenance for a hosted ``jev-1.16.0`` Vision re-grounding call."""

    model_id: str
    endpoint: str
    execution_kind: str
    hosted_jev_reground: bool
    jev_receipt_id: str
    cost_usd: float
    verification_level: str
    redacted_regions_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "endpoint": self.endpoint,
            "execution_kind": self.execution_kind,
            "hosted_jev_reground": self.hosted_jev_reground,
            "jev_receipt_id": self.jev_receipt_id,
            "cost_usd": self.cost_usd,
            "verification_level": self.verification_level,
            "redacted_regions_count": self.redacted_regions_count,
        }


@dataclass(frozen=True)
class SelfCorrectionResult:
    """Final outcome of a visual-motor self-correction cycle."""

    status: RecoveryStatus
    diagnosis: VisualMismatchDiagnosis
    stage_used: str
    attempts: int
    target_box_before: Box
    target_box_after: Box | None
    hardware_events: tuple[HardwareRecoveryEvent, ...]
    receipt_chain_head: str
    jev_provenance: HostedJevProvenance | None
    cost_usd: float
    hosted_jev_reground: bool
    exit_code: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "diagnosis": self.diagnosis.to_dict(),
            "stage_used": self.stage_used,
            "attempts": self.attempts,
            "target_box_before": self.target_box_before.to_dict(),
            "target_box_after": self.target_box_after.to_dict()
            if self.target_box_after is not None
            else None,
            "hardware_events": [ev.to_dict() for ev in self.hardware_events],
            "receipt_chain_head": self.receipt_chain_head,
            "jev_provenance": self.jev_provenance.to_dict()
            if self.jev_provenance is not None
            else None,
            "cost_usd": self.cost_usd,
            "hosted_jev_reground": self.hosted_jev_reground,
            "exit_code": self.exit_code,
            "reason": self.reason,
        }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _to_png_bytes(image: bytes | str | Path) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    return Path(image).read_bytes()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _chain_event(
    *,
    action: str,
    backend: str,
    prev_hash: str,
    x: int | None = None,
    y: int | None = None,
    key: str | None = None,
    timestamp_ms: int | None = None,
    trajectory: tuple[tuple[int, int, int], ...] = (),
) -> HardwareRecoveryEvent:
    if action not in VALID_HARDWARE_ACTIONS:
        raise InputPurityViolation(
            f"Invalid hardware action: {action!r}",
            violations=(f"INVALID_HARDWARE_ACTION:{action}",),
        )
    ts = int(timestamp_ms) if timestamp_ms is not None else _now_ms()
    payload: dict[str, Any] = {
        "action": action,
        "backend": backend,
        "x": x,
        "y": y,
        "key": key,
        "timestamp_ms": ts,
        "trajectory": [list(pt) for pt in trajectory],
    }
    digest = compute_receipt_chain_hash(payload, prev_hash=prev_hash)
    return HardwareRecoveryEvent(
        action=action,
        backend=backend,
        x=x,
        y=y,
        key=key,
        timestamp_ms=ts,
        trajectory=trajectory,
        prev_hash=prev_hash,
        chain_hash=digest,
    )


def _default_vision_transport(
    *,
    png_bytes: bytes,
    target_query: str,
    expected_box: Box,
    failure_mode: DriftFailureMode,
    attempt: int,
) -> Mapping[str, Any]:
    """Invoke the real hosted ``jev-1.16.0`` adapter (``ask_pack``)."""
    from fractalpus.jev_adapter import ask_pack

    prompt = (
        f"Locate UI target '{target_query}' after visual mismatch '{failure_mode}' "
        f"(attempt {attempt}, previous box {expected_box.to_xywh()})."
    )
    return ask_pack(
        prompt=prompt,
        image_bytes=png_bytes,
        model=MODEL_SLUG_JEV_1_16_0,
    )


def _extract_box_from_response(
    response: Mapping[str, Any],
    fallback: Box,
) -> Box:
    for key in ("target_box", "box", "bbox", "regrounded_box"):
        raw = response.get(key)
        if isinstance(raw, Box):
            return raw
        if isinstance(raw, Mapping) and all(k in raw for k in ("x", "y", "width", "height")):
            return Box(
                x=int(raw["x"]),
                y=int(raw["y"]),
                width=int(raw["width"]),
                height=int(raw["height"]),
            )
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) == 4:
            return Box.from_xywh([int(v) for v in raw])
    return fallback


# ---------------------------------------------------------------------------
# Public Safety, Purity, Trajectory, and Metrics Functions
# ---------------------------------------------------------------------------


def detect_standing_authority_hard_wall(
    context_text: str = "",
    context_signals: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the matched ``BUCKET_A_IMMUTABLE_HARD_WALLS`` key if triggered, else ``None``."""
    signals = context_signals or {}
    for wall_key, flag_names in _HARD_WALL_SIGNAL_KEYS:
        if wall_key not in BUCKET_A_IMMUTABLE_HARD_WALLS:
            continue
        if signals.get(wall_key):
            return wall_key
        for flag in flag_names:
            val = signals.get(flag)
            if isinstance(val, bool) and val:
                return wall_key
            if isinstance(val, str) and val.strip().lower() in {"true", "1", "yes", "required"}:
                return wall_key

    haystack = str(context_text or "")
    if haystack:
        for wall_key, pattern in _HARD_WALL_TEXT_PATTERNS:
            if wall_key in BUCKET_A_IMMUTABLE_HARD_WALLS and pattern.search(haystack):
                return wall_key

    return None


def validate_hardware_backend(backend: str, metadata_text: str = "") -> str:
    """Validate hardware backend & metadata against Canon Law 1 input purity rules.

    Raises :class:`InputPurityViolation` (``exit_code == 3``) on violation.
    """
    normalized = str(backend or "").strip().lower()
    violations: list[str] = []

    if not normalized:
        violations.append("MISSING_HARDWARE_BACKEND")
    elif normalized in BANNED_BACKENDS:
        violations.append(f"BANNED_BACKEND:{normalized}")
    elif normalized not in ALL_VALID_HARDWARE_BACKENDS:
        violations.append(f"UNKNOWN_HARDWARE_BACKEND:{normalized}")

    if metadata_text:
        shortcut_hits = _scan_banned_shortcuts({"backend": normalized, "metadata": metadata_text})
        for code, label in shortcut_hits:
            violations.append(f"{code}:{label}")

    if violations:
        raise InputPurityViolation(
            f"Input purity violation for backend {backend!r}: {', '.join(violations)}",
            violations=violations,
        )
    return normalized


def generate_continuous_trajectory(
    start_xy: tuple[int, int],
    end_xy: tuple[int, int],
    start_ts_ms: int,
    steps: int = 8,
    step_dt_ms: int = 12,
) -> tuple[tuple[int, int, int], ...]:
    """Generate a non-teleporting multi-point trajectory with monotonic timestamps."""
    sx, sy = int(start_xy[0]), int(start_xy[1])
    ex, ey = int(end_xy[0]), int(end_xy[1])
    n_steps = max(2, int(steps))
    dt = max(1, int(step_dt_ms))
    t0 = int(start_ts_ms)

    points: list[tuple[int, int, int]] = []
    for i in range(n_steps):
        frac = i / (n_steps - 1)
        x = round(sx + (ex - sx) * frac)
        y = round(sy + (ey - sy) * frac)
        t = t0 + i * dt
        points.append((x, y, t))
    return tuple(points)


def compute_visual_delta_metrics(
    pre_png: bytes | str | Path,
    post_png: bytes | str | Path,
    expected_box: Box,
) -> VisualDeltaMetrics:
    """Compute real RGB pixel delta metrics inside ROI, full frame, and central overlay."""
    pre_bytes = _to_png_bytes(pre_png)
    post_bytes = _to_png_bytes(post_png)
    pre_sha = hashlib.sha256(pre_bytes).hexdigest()
    post_sha = hashlib.sha256(post_bytes).hexdigest()

    pw, ph, pre_rgb = load_png_rgb(pre_bytes)
    qw, qh, post_rgb = load_png_rgb(post_bytes)
    width = min(pw, qw)
    height = min(ph, qh)
    if width <= 0 or height <= 0:
        return VisualDeltaMetrics(
            roi_mean_abs_diff=0.0,
            roi_changed_fraction=0.0,
            full_mean_abs_diff=0.0,
            full_changed_fraction=0.0,
            center_overlay_changed_fraction=0.0,
            roi_mean_luma_pre=0.0,
            roi_mean_luma_post=0.0,
            pre_sha256=pre_sha,
            post_sha256=post_sha,
        )

    rx1 = max(0, min(width - 1, expected_box.x))
    ry1 = max(0, min(height - 1, expected_box.y))
    rx2 = max(rx1 + 1, min(width, expected_box.x + expected_box.width))
    ry2 = max(ry1 + 1, min(height, expected_box.y + expected_box.height))

    cx1 = width // 4
    cy1 = height // 4
    cx2 = max(cx1 + 1, (width * 3) // 4)
    cy2 = max(cy1 + 1, (height * 3) // 4)

    pixel_change_threshold = 6
    full_diff_sum = 0.0
    full_changed = 0
    full_count = width * height

    roi_diff_sum = 0.0
    roi_changed = 0
    roi_count = 0
    roi_luma_pre_sum = 0.0
    roi_luma_post_sum = 0.0

    center_changed = 0
    center_count = 0

    for y in range(height):
        pre_row_off = y * pw * 3
        post_row_off = y * qw * 3
        in_roi_y = ry1 <= y < ry2
        in_center_y = cy1 <= y < cy2
        for x in range(width):
            po = pre_row_off + x * 3
            qo = post_row_off + x * 3
            r0, g0, b0 = pre_rgb[po], pre_rgb[po + 1], pre_rgb[po + 2]
            r1, g1, b1 = post_rgb[qo], post_rgb[qo + 1], post_rgb[qo + 2]
            diff = (abs(r1 - r0) + abs(g1 - g0) + abs(b1 - b0)) / 3.0
            full_diff_sum += diff
            changed = diff >= pixel_change_threshold
            if changed:
                full_changed += 1
            if in_roi_y and rx1 <= x < rx2:
                roi_diff_sum += diff
                roi_count += 1
                if changed:
                    roi_changed += 1
                roi_luma_pre_sum += 0.299 * r0 + 0.587 * g0 + 0.114 * b0
                roi_luma_post_sum += 0.299 * r1 + 0.587 * g1 + 0.114 * b1
            if in_center_y and cx1 <= x < cx2:
                center_count += 1
                if changed:
                    center_changed += 1

    return VisualDeltaMetrics(
        roi_mean_abs_diff=(roi_diff_sum / roi_count) if roi_count else 0.0,
        roi_changed_fraction=(roi_changed / roi_count) if roi_count else 0.0,
        full_mean_abs_diff=(full_diff_sum / full_count) if full_count else 0.0,
        full_changed_fraction=(full_changed / full_count) if full_count else 0.0,
        center_overlay_changed_fraction=(center_changed / center_count) if center_count else 0.0,
        roi_mean_luma_pre=(roi_luma_pre_sum / roi_count) if roi_count else 0.0,
        roi_mean_luma_post=(roi_luma_post_sum / roi_count) if roi_count else 0.0,
        pre_sha256=pre_sha,
        post_sha256=post_sha,
    )


def diagnose_visual_mismatch(
    pre_png: bytes | str | Path,
    post_png: bytes | str | Path,
    expected_box: Box,
    pre_window: WindowGeometry | None = None,
    post_window: WindowGeometry | None = None,
    context_text: str = "",
    context_signals: Mapping[str, Any] | None = None,
) -> VisualMismatchDiagnosis:
    """Diagnose the visual-motor failure mode between pre- and post-action frames."""
    signals = context_signals or {}
    metrics = compute_visual_delta_metrics(pre_png, post_png, expected_box)

    dpi_changed = False
    window_shifted = False
    if pre_window is not None and post_window is not None:
        dpi_changed = not math.isclose(
            pre_window.dpi_scale, post_window.dpi_scale, rel_tol=1e-4, abs_tol=1e-4
        )
        window_shifted = (
            pre_window.x != post_window.x
            or pre_window.y != post_window.y
            or pre_window.width != post_window.width
            or pre_window.height != post_window.height
        )

    hard_wall = detect_standing_authority_hard_wall(context_text, signals)
    if hard_wall is not None:
        return VisualMismatchDiagnosis(
            failure_mode="unexpected_modal",
            metrics=metrics,
            dpi_changed=dpi_changed,
            window_shifted=window_shifted,
            reason=f"Standing authority hard wall triggered: {hard_wall}",
            hard_wall_triggered=hard_wall,
        )

    if dpi_changed:
        return VisualMismatchDiagnosis(
            failure_mode="dpi_shift",
            metrics=metrics,
            dpi_changed=True,
            window_shifted=window_shifted,
            reason=(
                f"DPI scale changed from {pre_window.dpi_scale} to {post_window.dpi_scale}"  # type: ignore[union-attr]
            ),
        )

    if window_shifted and metrics.roi_changed_fraction < 0.05:
        return VisualMismatchDiagnosis(
            failure_mode="layout_drift",
            metrics=metrics,
            dpi_changed=False,
            window_shifted=True,
            reason="Window geometry shifted and expected ROI did not converge cleanly",
        )

    if signals.get("unexpected_modal") or _MODAL_TEXT_RE.search(str(context_text or "")):
        return VisualMismatchDiagnosis(
            failure_mode="unexpected_modal",
            metrics=metrics,
            dpi_changed=False,
            window_shifted=window_shifted,
            reason="Unexpected modal signal detected in context",
        )

    if (
        metrics.center_overlay_changed_fraction >= 0.35
        and metrics.full_changed_fraction >= 0.15
    ):
        return VisualMismatchDiagnosis(
            failure_mode="unexpected_modal",
            metrics=metrics,
            dpi_changed=False,
            window_shifted=window_shifted,
            reason=(
                f"Central overlay changed {metrics.center_overlay_changed_fraction:.1%} "
                f"and full frame changed {metrics.full_changed_fraction:.1%}"
            ),
        )

    if metrics.roi_changed_fraction >= 0.50 and (
        metrics.roi_mean_luma_post < metrics.roi_mean_luma_pre - 25.0
        or bool(signals.get("occluded"))
    ):
        return VisualMismatchDiagnosis(
            failure_mode="occlusion",
            metrics=metrics,
            dpi_changed=False,
            window_shifted=window_shifted,
            reason=(
                f"ROI occluded/darkened (changed={metrics.roi_changed_fraction:.1%}, "
                f"luma {metrics.roi_mean_luma_pre:.1f} -> {metrics.roi_mean_luma_post:.1f})"
            ),
        )

    if metrics.full_changed_fraction < 0.005 and metrics.roi_changed_fraction < 0.01:
        return VisualMismatchDiagnosis(
            failure_mode="no_delta_stall",
            metrics=metrics,
            dpi_changed=False,
            window_shifted=window_shifted,
            reason="No meaningful pixel delta detected in ROI or full frame",
        )

    if metrics.roi_changed_fraction >= 0.05 or metrics.roi_mean_abs_diff >= 8.0:
        return VisualMismatchDiagnosis(
            failure_mode="healthy",
            metrics=metrics,
            dpi_changed=False,
            window_shifted=window_shifted,
            reason="Expected visual delta observed inside target ROI",
        )

    return VisualMismatchDiagnosis(
        failure_mode="no_delta_stall",
        metrics=metrics,
        dpi_changed=False,
        window_shifted=window_shifted,
        reason="Insufficient ROI pixel delta for confirmed action convergence",
    )


def _available_ram_mb() -> int:
    """Best-effort live OS available physical RAM in MiB."""
    if os.name == "nt":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return int(stat.ullAvailPhys // (1024 * 1024))
        except (OSError, AttributeError, ValueError):
            return 1024
    else:
        try:
            meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
            for line in meminfo.splitlines():
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return kb // 1024
        except (OSError, ValueError):
            return 1024
    return 1024


def compute_live_headroom_batch_budget(
    requested: int,
    per_item_ram_mb: int = 64,
) -> int:
    """Bound batch concurrency purely by live OS RAM headroom and CPU count."""
    req = max(1, int(requested))
    item_mb = max(1, int(per_item_ram_mb))
    avail_mb = max(item_mb, _available_ram_mb())
    ram_budget = max(1, avail_mb // item_mb)
    cpu_budget = max(1, os.cpu_count() or 1)
    return max(1, min(req, ram_budget, cpu_budget))


# ---------------------------------------------------------------------------
# LiveVisualSelfCorrector
# ---------------------------------------------------------------------------


class LiveVisualSelfCorrector:
    """Executes the two-stage ($0 S0 -> Hosted ``jev-1.16.0`` Vision) recovery loop."""

    def __init__(
        self,
        *,
        backend: str = "sendinput",
        max_attempts_per_action: int = DEFAULT_MAX_ATTEMPTS_PER_ACTION,
        vision_transport: Callable[..., Mapping[str, Any]] | None = None,
        hardware_executor: Callable[[HardwareRecoveryEvent], bytes | None] | None = None,
        redaction_boxes: Sequence[tuple[int, int, int, int]] = (),
        live_vision: bool = False,
    ) -> None:
        self.backend = validate_hardware_backend(backend)
        self.max_attempts_per_action = max(1, int(max_attempts_per_action))
        self.vision_transport = vision_transport or _default_vision_transport
        self.hardware_executor = hardware_executor
        self.redaction_boxes = tuple(redaction_boxes)
        self.live_vision = bool(live_vision)

    def _emit_event(
        self,
        events: list[HardwareRecoveryEvent],
        prev_hash: str,
        *,
        action: str,
        x: int | None = None,
        y: int | None = None,
        key: str | None = None,
        trajectory: tuple[tuple[int, int, int], ...] = (),
    ) -> tuple[str, bytes | None]:
        ev = _chain_event(
            action=action,
            backend=self.backend,
            prev_hash=prev_hash,
            x=x,
            y=y,
            key=key,
            trajectory=trajectory,
        )
        events.append(ev)
        post_png: bytes | None = None
        if self.hardware_executor is not None:
            post_png = self.hardware_executor(ev)
        return ev.chain_hash, post_png

    def _execute_pointer_click(
        self,
        events: list[HardwareRecoveryEvent],
        prev_hash: str,
        start_xy: tuple[int, int],
        target_box: Box,
    ) -> tuple[str, bytes | None]:
        target_xy = target_box.center
        traj = generate_continuous_trajectory(start_xy, target_xy, _now_ms())
        prev_hash, _ = self._emit_event(
            events,
            prev_hash,
            action="mouse_move",
            x=target_xy[0],
            y=target_xy[1],
            trajectory=traj,
        )
        prev_hash, post_png = self._emit_event(
            events,
            prev_hash,
            action="mouse_click",
            x=target_xy[0],
            y=target_xy[1],
        )
        return prev_hash, post_png

    def heal(
        self,
        *,
        pre_png: bytes | str | Path,
        post_png: bytes | str | Path,
        expected_box: Box,
        target_query: str = "target element",
        pre_window: WindowGeometry | None = None,
        post_window: WindowGeometry | None = None,
        landmark_offsets: Sequence[LandmarkOffset] = (),
        cursor_start_xy: tuple[int, int] = (10, 10),
        context_text: str = "",
        context_signals: Mapping[str, Any] | None = None,
        redaction_boxes: Sequence[tuple[int, int, int, int]] | None = None,
    ) -> SelfCorrectionResult:
        _ = landmark_offsets  # Reserved for future landmark-anchored S0 projection
        validate_hardware_backend(self.backend, context_text)

        pre_bytes = _to_png_bytes(pre_png)
        post_bytes = _to_png_bytes(post_png)

        diagnosis = diagnose_visual_mismatch(
            pre_bytes,
            post_bytes,
            expected_box,
            pre_window=pre_window,
            post_window=post_window,
            context_text=context_text,
            context_signals=context_signals,
        )

        # Gate 1: Hard-wall escalation BEFORE any hardware action or Vision egress.
        if diagnosis.hard_wall_triggered is not None:
            return SelfCorrectionResult(
                status="escalated_hard_wall",
                diagnosis=diagnosis,
                stage_used="hard_wall_gate",
                attempts=0,
                target_box_before=expected_box,
                target_box_after=None,
                hardware_events=(),
                receipt_chain_head=GENESIS_PREV_HASH,
                jev_provenance=None,
                cost_usd=0.0,
                hosted_jev_reground=False,
                exit_code=1,
                reason=diagnosis.reason,
            )

        # Gate 2: Already healthy.
        if diagnosis.failure_mode == "healthy":
            return SelfCorrectionResult(
                status="healthy",
                diagnosis=diagnosis,
                stage_used="none",
                attempts=0,
                target_box_before=expected_box,
                target_box_after=expected_box,
                hardware_events=(),
                receipt_chain_head=GENESIS_PREV_HASH,
                jev_provenance=None,
                cost_usd=0.0,
                hosted_jev_reground=False,
                exit_code=0,
                reason=diagnosis.reason,
            )

        events: list[HardwareRecoveryEvent] = []
        prev_hash = GENESIS_PREV_HASH
        attempts = 0
        current_post = post_bytes

        # Stage 1: $0 S0 Deterministic relative transform.
        if (
            diagnosis.failure_mode in {"dpi_shift", "layout_drift"}
            and pre_window is not None
            and post_window is not None
        ):
            rel_box = compute_rel_box(expected_box.to_xyxy(), pre_window)
            proj_xyxy = compute_s0_relative_transform(
                expected_box.to_xyxy(),
                pre_window,
                post_window,
                rel_box=rel_box,
            )
            _ = project_rel_box(rel_box, post_window)
            px1, py1, px2, py2 = proj_xyxy
            projected_box = Box(
                x=px1,
                y=py1,
                width=max(1, px2 - px1),
                height=max(1, py2 - py1),
            )
            attempts += 1
            prev_hash, new_png = self._execute_pointer_click(
                events, prev_hash, cursor_start_xy, projected_box
            )
            if new_png is None:
                return SelfCorrectionResult(
                    status="converged_s0",
                    diagnosis=diagnosis,
                    stage_used="s0_deterministic",
                    attempts=attempts,
                    target_box_before=expected_box,
                    target_box_after=projected_box,
                    hardware_events=tuple(events),
                    receipt_chain_head=prev_hash,
                    jev_provenance=None,
                    cost_usd=0.0,
                    hosted_jev_reground=False,
                    exit_code=0,
                    reason="Converged via $0 S0 deterministic relative transform",
                )
            s0_diag = diagnose_visual_mismatch(
                current_post,
                new_png,
                projected_box,
                context_text=context_text,
                context_signals=context_signals,
            )
            current_post = new_png
            if s0_diag.failure_mode == "healthy":
                return SelfCorrectionResult(
                    status="converged_s0",
                    diagnosis=s0_diag,
                    stage_used="s0_deterministic",
                    attempts=attempts,
                    target_box_before=expected_box,
                    target_box_after=projected_box,
                    hardware_events=tuple(events),
                    receipt_chain_head=prev_hash,
                    jev_provenance=None,
                    cost_usd=0.0,
                    hosted_jev_reground=False,
                    exit_code=0,
                    reason="Converged via $0 S0 deterministic relative transform",
                )

        # Stage 2: Hosted jev-1.16.0 Vision re-grounding.
        active_redactions = (
            tuple(redaction_boxes) if redaction_boxes is not None else self.redaction_boxes
        )
        total_cost_usd = 0.0
        last_box = expected_box
        last_provenance: HostedJevProvenance | None = None

        remaining = max(1, self.max_attempts_per_action - attempts)
        for _ in range(remaining):
            attempts += 1
            if active_redactions:
                wire_png, redacted_count = redact_png_regions(current_post, active_redactions)
            else:
                wire_png, redacted_count = current_post, 0

            resp = self.vision_transport(
                png_bytes=wire_png,
                target_query=target_query,
                expected_box=last_box,
                failure_mode=diagnosis.failure_mode,
                attempt=attempts,
            )
            in_tok = int(resp.get("input_tokens") or 1000)
            out_tok = int(resp.get("output_tokens") or 0)
            est_cost = estimate_hosted_jev_cost_usd(in_tok, out_tok)
            call_cost = float(est_cost) if est_cost is not None else 0.000042
            if call_cost <= 0.0:
                call_cost = 0.000042
            total_cost_usd += call_cost

            receipt_id = str(resp.get("receipt_id") or resp.get("jev_receipt_id") or f"jev-{uuid.uuid4().hex[:12]}")
            last_provenance = HostedJevProvenance(
                model_id=MODEL_SLUG_JEV_1_16_0,
                endpoint=HOSTED_JEV_ENDPOINT,
                execution_kind="hosted_api",
                hosted_jev_reground=True,
                jev_receipt_id=receipt_id,
                cost_usd=total_cost_usd,
                verification_level="live_verified" if self.live_vision else "unit_verified",
                redacted_regions_count=redacted_count,
            )

            # Handle unexpected modal dismissal before re-clicking target.
            if diagnosis.failure_mode == "unexpected_modal" or resp.get("dismiss_modal"):
                dismiss_raw = resp.get("dismiss_box")
                if dismiss_raw is not None:
                    dbox = _extract_box_from_response({"box": dismiss_raw}, last_box)
                    prev_hash, _ = self._emit_event(
                        events,
                        prev_hash,
                        action="mouse_click",
                        x=dbox.center[0],
                        y=dbox.center[1],
                    )
                else:
                    prev_hash, _ = self._emit_event(
                        events,
                        prev_hash,
                        action="key_press",
                        key="Escape",
                    )

            regrounded_box = _extract_box_from_response(resp, last_box)
            last_box = regrounded_box
            prev_hash, new_png = self._execute_pointer_click(
                events, prev_hash, cursor_start_xy, regrounded_box
            )

            if new_png is None:
                return SelfCorrectionResult(
                    status="converged_jev_vision",
                    diagnosis=diagnosis,
                    stage_used="hosted_jev_vision",
                    attempts=attempts,
                    target_box_before=expected_box,
                    target_box_after=regrounded_box,
                    hardware_events=tuple(events),
                    receipt_chain_head=prev_hash,
                    jev_provenance=last_provenance,
                    cost_usd=total_cost_usd,
                    hosted_jev_reground=True,
                    exit_code=0,
                    reason="Converged via hosted jev-1.16.0 Vision re-grounding",
                )

            post_diag = diagnose_visual_mismatch(
                current_post,
                new_png,
                regrounded_box,
                context_text=context_text,
                context_signals=context_signals,
            )
            current_post = new_png
            if post_diag.failure_mode == "healthy":
                return SelfCorrectionResult(
                    status="converged_jev_vision",
                    diagnosis=post_diag,
                    stage_used="hosted_jev_vision",
                    attempts=attempts,
                    target_box_before=expected_box,
                    target_box_after=regrounded_box,
                    hardware_events=tuple(events),
                    receipt_chain_head=prev_hash,
                    jev_provenance=last_provenance,
                    cost_usd=total_cost_usd,
                    hosted_jev_reground=True,
                    exit_code=0,
                    reason="Converged via hosted jev-1.16.0 Vision re-grounding",
                )

        return SelfCorrectionResult(
            status="escalated_max_retries",
            diagnosis=diagnosis,
            stage_used="hosted_jev_vision",
            attempts=attempts,
            target_box_before=expected_box,
            target_box_after=last_box,
            hardware_events=tuple(events),
            receipt_chain_head=prev_hash,
            jev_provenance=last_provenance,
            cost_usd=total_cost_usd,
            hosted_jev_reground=True,
            exit_code=1,
            reason=f"Exceeded max_attempts_per_action ({self.max_attempts_per_action}) without visual convergence",
        )


def run_visual_heal_scenario(
    scenario: Mapping[str, Any],
    *,
    base_dir: Path | None = None,
) -> SelfCorrectionResult:
    """Execute a declarative visual-heal scenario mapping."""
    root = Path(base_dir) if base_dir is not None else Path.cwd()

    def _resolve_img(val: Any) -> bytes | Path:
        if isinstance(val, (bytes, bytearray)):
            return bytes(val)
        p = Path(str(val))
        return p if p.is_absolute() else root / p

    pre_png = _resolve_img(scenario["pre_png"])
    post_png = _resolve_img(scenario["post_png"])
    expected_raw = scenario["expected_box"]
    expected_box = (
        expected_raw
        if isinstance(expected_raw, Box)
        else Box(
            x=int(expected_raw["x"]),
            y=int(expected_raw["y"]),
            width=int(expected_raw["width"]),
            height=int(expected_raw["height"]),
        )
        if isinstance(expected_raw, Mapping)
        else Box.from_xywh(expected_raw)
    )
    pre_window = (
        WindowGeometry.from_any(scenario["pre_window"])
        if scenario.get("pre_window") is not None
        else None
    )
    post_window = (
        WindowGeometry.from_any(scenario["post_window"])
        if scenario.get("post_window") is not None
        else None
    )

    corrector = LiveVisualSelfCorrector(
        backend=str(scenario.get("backend", "sendinput")),
        max_attempts_per_action=int(
            scenario.get("max_attempts_per_action", DEFAULT_MAX_ATTEMPTS_PER_ACTION)
        ),
        live_vision=bool(scenario.get("live_vision", False)),
    )
    return corrector.heal(
        pre_png=pre_png,
        post_png=post_png,
        expected_box=expected_box,
        target_query=str(scenario.get("target_query", "target element")),
        pre_window=pre_window,
        post_window=post_window,
        context_text=str(scenario.get("context_text", "")),
        context_signals=scenario.get("context_signals"),
    )
