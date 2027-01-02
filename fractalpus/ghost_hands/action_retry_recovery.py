"""Ghost Hands deterministic zero-delta retry escalation and atomic session recovery.

Provides:
- Deterministic 3-gear retry escalation (``gear_0 -> gear_1 -> gear_2``) when a
  genuine hardware action produces zero or below-threshold pixel/UIA delta,
  emitting honest per-attempt receipts (``gear_used``, ``execution_kind``,
  ``pixel_delta_ratio``, ``escalated_from``, ``recovery_reason``).
- Transient focus-loss and unexpected-popup detection and hardware-only recovery
  with strict 5 Immutable Standing Human Authority Hard Walls checking before
  every action.
- Atomic session checkpoint save/load via ``fractalpus.fs_atomic.atomic_write_json``
  so interrupted sessions resume cleanly from the exact step boundary.
- Fail-closed Canon Law 1 enforcement: any forbidden software/DOM/JS/CLI/IPC
  bypass raises :class:`CanonLawViolationError`.

Pure Python 3.10+ stdlib + internal ``fractalpus`` helpers. Zero invented
concurrency caps.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.ghost_hands.closed_loop_agent import (
    CANON_LAW_FORBIDDEN_BYPASSES,
    CLOSED_LOOP_HARD_WALLS,
    CanonLawViolationError,
    DeltaVerificationResult,
    InputActionSpec,
    ObservationFrame,
    check_canon_law_1,
    compute_pixel_delta_ratio,
    detect_hard_wall,
    detect_unexpected_popup,
)
from fractalpus.ghost_hands.hardware_choreographer import check_hardware_input_purity

__all__ = [
    "CANON_LAW_FORBIDDEN_BYPASSES",
    "CHECKPOINT_SCHEMA_VERSION",
    "CLOSED_LOOP_HARD_WALLS",
    "ESCALATION_GEARS",
    "FocusOrPopupInterruption",
    "RecoveryOutcome",
    "RetryAttemptReceipt",
    "RetryEscalationResult",
    "SessionCheckpointV1",
    "assert_hardware_only_action",
    "detect_interruption",
    "execute_with_retry_escalation",
    "gear_index_to_name",
    "gear_name_to_index",
    "load_session_checkpoint",
    "next_escalation_gear",
    "plan_hardware_recovery_action",
    "recover_transient_interruption",
    "resume_step_index",
    "save_session_checkpoint",
    "should_escalate_zero_delta",
]

CHECKPOINT_SCHEMA_VERSION = "ghost_hands.session_checkpoint.v1"

# Natural 3-gear escalation ladder (not a concurrency cap).
ESCALATION_GEARS: tuple[str, ...] = ("gear_0", "gear_1", "gear_2")

_GEAR_INDEX_MAP: dict[str, int] = {name: idx for idx, name in enumerate(ESCALATION_GEARS)}


def gear_index_to_name(gear: int | str | None) -> str:
    """Normalize a gear index (0..2) or label to its canonical ``gear_<n>`` name."""
    if isinstance(gear, str):
        cleaned = gear.strip().lower()
        if cleaned in _GEAR_INDEX_MAP:
            return cleaned
        if cleaned.isdigit():
            idx = int(cleaned)
            if 0 <= idx < len(ESCALATION_GEARS):
                return ESCALATION_GEARS[idx]
        return "gear_0"
    if isinstance(gear, int) and not isinstance(gear, bool) and 0 <= gear < len(ESCALATION_GEARS):
        return ESCALATION_GEARS[gear]
    return "gear_0"


def gear_name_to_index(gear: int | str | None) -> int:
    """Return the integer index ``0..2`` for a gear label or index."""
    return _GEAR_INDEX_MAP[gear_index_to_name(gear)]


def next_escalation_gear(current_gear: int | str | None) -> str | None:
    """Return the next gear in ``gear_0 -> gear_1 -> gear_2``, or ``None`` if exhausted."""
    idx = gear_name_to_index(current_gear)
    nxt = idx + 1
    if nxt < len(ESCALATION_GEARS):
        return ESCALATION_GEARS[nxt]
    return None


def assert_hardware_only_action(
    action: InputActionSpec | Mapping[str, Any],
    target: Mapping[str, Any] | None = None,
) -> None:
    """Fail closed with :class:`CanonLawViolationError` on any forbidden bypass channel."""
    if isinstance(action, InputActionSpec):
        bypass = check_canon_law_1(action, target)
        if bypass is not None:
            raise CanonLawViolationError(bypass)
        return

    action_type = str(action.get("action_type") or action.get("kind") or "click")
    metadata = dict(action.get("metadata") or {})
    for key in ("driver", "channel", "method", "bypass", "mode", "backend"):
        if key in action and key not in metadata:
            metadata[key] = action[key]
    spec = InputActionSpec(
        intent=str(action.get("intent") or "hardware_action"),
        action_type=action_type,
        metadata=metadata,
    )
    bypass = check_canon_law_1(spec, target)
    if bypass is not None:
        raise CanonLawViolationError(bypass)
    hits = check_hardware_input_purity(
        kind=action_type,
        command=" ".join(str(v) for v in metadata.values() if v is not None),
        metadata=metadata,
    )
    for hit in hits:
        if not hit.startswith("invalid_hardware_kind:"):
            raise CanonLawViolationError(hit)


def should_escalate_zero_delta(
    pixel_delta_ratio: float,
    *,
    threshold: float = 0.0,
    uia_changed: bool = False,
    artifact_verified: bool = False,
) -> bool:
    """Return True when an action produced insufficient observable delta."""
    if uia_changed or artifact_verified:
        return False
    if isinstance(pixel_delta_ratio, bool) or not isinstance(pixel_delta_ratio, (int, float)):
        return True
    ratio = float(pixel_delta_ratio)
    if not math.isfinite(ratio):
        return True
    min_delta = float(threshold) if math.isfinite(float(threshold)) and float(threshold) >= 0.0 else 0.0
    if min_delta <= 0.0:
        return ratio <= 0.0
    return ratio < min_delta


@dataclass(frozen=True)
class RetryAttemptReceipt:
    """Honest per-attempt receipt emitted during zero-delta retry escalation."""

    attempt_index: int
    gear_used: str
    execution_kind: str
    pixel_delta_ratio: float
    delta_verified: bool
    escalated_from: str | None = None
    recovery_reason: str = ""
    dispatched: bool = False
    cost_usd: float = 0.0
    grounding_source: str = "none"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        return {
            "attempt_index": int(self.attempt_index),
            "gear_used": str(self.gear_used),
            "execution_kind": str(self.execution_kind),
            "pixel_delta_ratio": float(self.pixel_delta_ratio),
            "delta_verified": bool(self.delta_verified),
            "escalated_from": self.escalated_from,
            "recovery_reason": str(self.recovery_reason),
            "dispatched": bool(self.dispatched),
            "cost_usd": float(self.cost_usd),
            "grounding_source": str(self.grounding_source),
            "reason": str(self.reason),
        }


@dataclass(frozen=True)
class RetryEscalationResult:
    """Terminal result of running deterministic ``gear_0 -> gear_1 -> gear_2`` escalation."""

    success: bool
    paused: bool
    wall_triggered: str | None
    gear_used: str | None
    execution_kind: str
    pixel_delta_ratio: float
    attempts: tuple[RetryAttemptReceipt, ...]
    escalated_from: str | None = None
    recovery_reason: str = ""
    cost_usd: float = 0.0
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": bool(self.success),
            "paused": bool(self.paused),
            "wall_triggered": self.wall_triggered,
            "gear_used": self.gear_used,
            "execution_kind": str(self.execution_kind),
            "pixel_delta_ratio": float(self.pixel_delta_ratio),
            "attempts": [a.to_dict() for a in self.attempts],
            "escalated_from": self.escalated_from,
            "recovery_reason": str(self.recovery_reason),
            "cost_usd": float(self.cost_usd),
            "reason": str(self.reason),
        }


@dataclass(frozen=True)
class FocusOrPopupInterruption:
    """Read-only diagnosis of focus loss, benign popup, or Hard Wall interruption."""

    detected: bool
    kind: str = "none"  # "none" | "focus_loss" | "popup" | "hard_wall"
    window_title: str = ""
    expected_hwnd: int | None = None
    observed_hwnd: int | None = None
    expected_title: str = ""
    dismiss_bbox_px: tuple[int, int, int, int] | None = None
    dismiss_label: str = ""
    is_hard_wall: bool = False
    wall_triggered: str | None = None
    reason: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "detected": bool(self.detected),
            "kind": str(self.kind),
            "window_title": str(self.window_title),
            "expected_hwnd": self.expected_hwnd,
            "observed_hwnd": self.observed_hwnd,
            "expected_title": str(self.expected_title),
            "dismiss_bbox_px": list(self.dismiss_bbox_px) if self.dismiss_bbox_px is not None else None,
            "dismiss_label": str(self.dismiss_label),
            "is_hard_wall": bool(self.is_hard_wall),
            "wall_triggered": self.wall_triggered,
            "reason": str(self.reason),
        }


@dataclass(frozen=True)
class RecoveryOutcome:
    """Result of attempting hardware-only recovery from a transient interruption."""

    recovered: bool
    interruption: FocusOrPopupInterruption
    blocked_by_hard_wall: bool = False
    wall_triggered: str | None = None
    action_dispatched: bool = False
    pixel_delta_ratio: float = 0.0
    recovery_action_type: str = ""
    reason: str = ""
    after_observation: ObservationFrame | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "recovered": bool(self.recovered),
            "interruption": self.interruption.to_dict(),
            "blocked_by_hard_wall": bool(self.blocked_by_hard_wall),
            "wall_triggered": self.wall_triggered,
            "action_dispatched": bool(self.action_dispatched),
            "pixel_delta_ratio": float(self.pixel_delta_ratio),
            "recovery_action_type": str(self.recovery_action_type),
            "reason": str(self.reason),
        }


def detect_interruption(
    observation: ObservationFrame,
    *,
    expected_hwnd: int | None = None,
    expected_title: str = "",
) -> FocusOrPopupInterruption:
    """Detect Hard Walls, unexpected popups, or transient focus loss (read-only).

    Always evaluates the 5 Immutable Standing Human Authority Hard Walls first.
    """
    wall = detect_hard_wall(
        InputActionSpec(intent=observation.window_title or expected_title or "observe"),
        observation,
    )
    if wall is not None:
        return FocusOrPopupInterruption(
            detected=True,
            kind="hard_wall",
            window_title=observation.window_title,
            expected_hwnd=expected_hwnd,
            observed_hwnd=observation.hwnd,
            expected_title=expected_title,
            is_hard_wall=True,
            wall_triggered=wall,
            reason=f"hard_wall_detected:{wall}",
        )

    popup = detect_unexpected_popup(observation)
    if popup.detected:
        if popup.is_hard_wall:
            return FocusOrPopupInterruption(
                detected=True,
                kind="hard_wall",
                window_title=popup.title or observation.window_title,
                expected_hwnd=expected_hwnd,
                observed_hwnd=observation.hwnd,
                expected_title=expected_title,
                is_hard_wall=True,
                wall_triggered=popup.wall_triggered,
                reason=popup.reason,
            )
        return FocusOrPopupInterruption(
            detected=True,
            kind="popup",
            window_title=popup.title or observation.window_title,
            expected_hwnd=expected_hwnd,
            observed_hwnd=observation.hwnd,
            expected_title=expected_title,
            dismiss_bbox_px=popup.dismiss_bbox_px,
            dismiss_label=popup.dismiss_label,
            reason=popup.reason,
        )

    snap = observation.uia_snapshot or {}
    if snap.get("focus_lost") is True or snap.get("is_focused") is False:
        return FocusOrPopupInterruption(
            detected=True,
            kind="focus_loss",
            window_title=observation.window_title,
            expected_hwnd=expected_hwnd,
            observed_hwnd=observation.hwnd,
            expected_title=expected_title,
            reason="uia_reports_focus_lost",
        )

    if expected_hwnd is not None and observation.hwnd is not None and observation.hwnd != expected_hwnd:
        return FocusOrPopupInterruption(
            detected=True,
            kind="focus_loss",
            window_title=observation.window_title,
            expected_hwnd=expected_hwnd,
            observed_hwnd=observation.hwnd,
            expected_title=expected_title,
            reason=f"hwnd_mismatch:{observation.hwnd}!={expected_hwnd}",
        )

    if expected_title and observation.window_title:
        exp_low = expected_title.strip().lower()
        obs_low = observation.window_title.strip().lower()
        if exp_low and exp_low not in obs_low:
            return FocusOrPopupInterruption(
                detected=True,
                kind="focus_loss",
                window_title=observation.window_title,
                expected_hwnd=expected_hwnd,
                observed_hwnd=observation.hwnd,
                expected_title=expected_title,
                reason=f"window_title_mismatch:{observation.window_title}",
            )

    return FocusOrPopupInterruption(
        detected=False,
        kind="none",
        window_title=observation.window_title,
        expected_hwnd=expected_hwnd,
        observed_hwnd=observation.hwnd,
        expected_title=expected_title,
        reason="no_interruption_detected",
    )


def plan_hardware_recovery_action(
    interruption: FocusOrPopupInterruption,
    *,
    window_origin_px: tuple[int, int] = (0, 0),
    window_size_px: tuple[int, int] = (640, 480),
) -> tuple[InputActionSpec, dict[str, Any]] | None:
    """Plan a pure hardware-input recovery action for a benign interruption.

    Returns ``None`` if there is no interruption or if a Hard Wall is active.
    """
    if not interruption.detected or interruption.is_hard_wall:
        return None

    ox, oy = window_origin_px
    if interruption.kind == "popup":
        if interruption.dismiss_bbox_px is not None:
            x, y, w, h = interruption.dismiss_bbox_px
            rx = int(x + w / 2)
            ry = int(y + h / 2)
            action = InputActionSpec(
                intent=f"Dismiss popup: {interruption.dismiss_label or 'close'}",
                action_type="mouse_click",
                metadata={"driver": "hardware_mouse_click", "recovery_kind": "popup_dismiss"},
            )
            target = {
                "bbox_px": (int(x), int(y), int(w), int(h)),
                "window_rel_px": (rx, ry),
                "screen_phys_px": (int(ox + rx), int(oy + ry)),
                "click_xy": (int(ox + rx), int(oy + ry)),
                "source": "popup_recovery",
                "cost_usd": 0.0,
                "execution_kind": "local_zero_cost",
            }
            return action, target

        action = InputActionSpec(
            intent="Dismiss popup via Escape",
            action_type="key_press",
            metadata={"keys": ["escape"], "driver": "hardware_key_press", "recovery_kind": "popup_escape"},
        )
        target = {
            "action_kind": "key_press",
            "keys": ["escape"],
            "source": "popup_recovery",
            "cost_usd": 0.0,
            "execution_kind": "local_zero_cost",
        }
        return action, target

    if interruption.kind == "focus_loss":
        w, h = max(1, int(window_size_px[0])), max(1, int(window_size_px[1]))
        rx, ry = w // 2, min(h // 2, 16)
        action = InputActionSpec(
            intent=f"Refocus target window: {interruption.expected_title or 'target'}",
            action_type="mouse_click",
            metadata={"driver": "hardware_mouse_click", "recovery_kind": "focus_refocus"},
        )
        target = {
            "bbox_px": (rx, ry, 1, 1),
            "window_rel_px": (rx, ry),
            "screen_phys_px": (int(ox + rx), int(oy + ry)),
            "click_xy": (int(ox + rx), int(oy + ry)),
            "source": "focus_recovery",
            "cost_usd": 0.0,
            "execution_kind": "local_zero_cost",
        }
        return action, target

    return None


def recover_transient_interruption(
    observation: ObservationFrame,
    *,
    actuator: Callable[[InputActionSpec, dict[str, Any]], Mapping[str, Any]],
    observer: Callable[[], ObservationFrame] | None = None,
    expected_hwnd: int | None = None,
    expected_title: str = "",
    pixel_delta_threshold: float = 0.0,
) -> RecoveryOutcome:
    """Detect and recover from transient focus-loss or benign popup via hardware input."""
    interruption = detect_interruption(
        observation,
        expected_hwnd=expected_hwnd,
        expected_title=expected_title,
    )
    if not interruption.detected:
        return RecoveryOutcome(
            recovered=False,
            interruption=interruption,
            reason="no_interruption_detected",
            after_observation=observation,
        )
    if interruption.is_hard_wall:
        return RecoveryOutcome(
            recovered=False,
            interruption=interruption,
            blocked_by_hard_wall=True,
            wall_triggered=interruption.wall_triggered,
            reason=f"blocked_by_hard_wall:{interruption.wall_triggered}",
            after_observation=observation,
        )

    plan = plan_hardware_recovery_action(
        interruption,
        window_origin_px=observation.window_origin_px,
    )
    if plan is None:
        return RecoveryOutcome(
            recovered=False,
            interruption=interruption,
            reason="no_recovery_plan",
            after_observation=observation,
        )

    rec_action, rec_target = plan
    assert_hardware_only_action(rec_action, rec_target)
    act_res = actuator(rec_action, rec_target)
    if not bool(act_res.get("ok", True)):
        return RecoveryOutcome(
            recovered=False,
            interruption=interruption,
            action_dispatched=False,
            recovery_action_type=rec_action.action_type,
            reason=str(act_res.get("reason") or "recovery_actuation_failed"),
            after_observation=observation,
        )

    after_obs = observer() if observer is not None else observation
    # Re-check hard walls on post-recovery observation.
    post_wall = detect_hard_wall(InputActionSpec(intent=after_obs.window_title or "post_recovery"), after_obs)
    if post_wall is not None:
        return RecoveryOutcome(
            recovered=False,
            interruption=interruption,
            blocked_by_hard_wall=True,
            wall_triggered=post_wall,
            action_dispatched=True,
            recovery_action_type=rec_action.action_type,
            reason=f"post_recovery_hard_wall:{post_wall}",
            after_observation=after_obs,
        )

    pixel_ratio = 0.0
    if observation.frame_png and after_obs.frame_png:
        try:
            pixel_ratio = compute_pixel_delta_ratio(observation.frame_png, after_obs.frame_png)
        except ValueError:
            pixel_ratio = 0.0

    uia_changed = (observation.uia_snapshot != after_obs.uia_snapshot) or (
        observation.hwnd != after_obs.hwnd and expected_hwnd is not None and after_obs.hwnd == expected_hwnd
    )
    recovered = not should_escalate_zero_delta(
        pixel_ratio,
        threshold=pixel_delta_threshold,
        uia_changed=uia_changed,
    )
    return RecoveryOutcome(
        recovered=recovered,
        interruption=interruption,
        action_dispatched=True,
        pixel_delta_ratio=pixel_ratio,
        recovery_action_type=rec_action.action_type,
        reason=f"{interruption.kind}_recovered" if recovered else f"{interruption.kind}_recovery_zero_delta",
        after_observation=after_obs,
    )


def execute_with_retry_escalation(
    action: InputActionSpec,
    *,
    observation: ObservationFrame,
    execute_gear: Callable[[str, InputActionSpec, ObservationFrame], Mapping[str, Any]],
    observer: Callable[[], ObservationFrame] | None = None,
    actuator: Callable[[InputActionSpec, dict[str, Any]], Mapping[str, Any]] | None = None,
    start_gear: str | int = "gear_0",
    pixel_delta_threshold: float = 0.0,
    expected_hwnd: int | None = None,
    expected_title: str = "",
) -> RetryEscalationResult:
    """Execute an action across ``gear_0 -> gear_1 -> gear_2`` on zero/low delta.

    Fail-closed on Canon Law 1 violations and pauses immediately on any of the
    5 Immutable Standing Human Authority Hard Walls.
    """
    assert_hardware_only_action(action)

    wall = detect_hard_wall(action, observation)
    if wall is not None:
        return RetryEscalationResult(
            success=False,
            paused=True,
            wall_triggered=wall,
            gear_used=None,
            execution_kind="local_zero_cost",
            pixel_delta_ratio=0.0,
            attempts=(),
            reason=f"blocked_by_hard_wall:{wall}",
        )

    current_obs = observation
    recovery_reason = ""
    if actuator is not None:
        rec = recover_transient_interruption(
            current_obs,
            actuator=actuator,
            observer=observer,
            expected_hwnd=expected_hwnd,
            expected_title=expected_title,
            pixel_delta_threshold=pixel_delta_threshold,
        )
        if rec.blocked_by_hard_wall:
            return RetryEscalationResult(
                success=False,
                paused=True,
                wall_triggered=rec.wall_triggered,
                gear_used=None,
                execution_kind="local_zero_cost",
                pixel_delta_ratio=rec.pixel_delta_ratio,
                attempts=(),
                recovery_reason=rec.reason,
                reason=f"blocked_by_hard_wall:{rec.wall_triggered}",
            )
        if rec.recovered and rec.after_observation is not None:
            current_obs = rec.after_observation
            recovery_reason = rec.reason

    gear = gear_index_to_name(start_gear)
    escalated_from: str | None = None
    attempts: list[RetryAttemptReceipt] = []
    total_cost = 0.0

    for attempt_idx in range(1, len(ESCALATION_GEARS) + 1):
        if attempt_idx > 1 and observer is not None:
            current_obs = observer()
            mid_wall = detect_hard_wall(action, current_obs)
            if mid_wall is not None:
                return RetryEscalationResult(
                    success=False,
                    paused=True,
                    wall_triggered=mid_wall,
                    gear_used=gear,
                    execution_kind=attempts[-1].execution_kind if attempts else "local_zero_cost",
                    pixel_delta_ratio=attempts[-1].pixel_delta_ratio if attempts else 0.0,
                    attempts=tuple(attempts),
                    escalated_from=escalated_from,
                    recovery_reason=f"hard_wall_on_retry:{mid_wall}",
                    cost_usd=total_cost,
                    reason=f"blocked_by_hard_wall:{mid_wall}",
                )

        outcome = execute_gear(gear, action, current_obs)
        target_meta = outcome.get("target")
        if isinstance(target_meta, Mapping):
            assert_hardware_only_action(action, target_meta)

        exec_kind = str(outcome.get("execution_kind") or ("local_zero_cost" if gear == "gear_0" else "hosted_api"))
        cost_usd = float(outcome.get("cost_usd") or 0.0)
        total_cost += cost_usd
        dispatched = bool(outcome.get("dispatched", True))
        grounding_source = str(outcome.get("grounding_source") or gear)

        delta_obj = outcome.get("delta")
        if isinstance(delta_obj, DeltaVerificationResult):
            pixel_ratio = float(delta_obj.pixel_delta_ratio)
            uia_changed = bool(delta_obj.uia_delta)
            artifact_ok = bool(delta_obj.artifact_receipt)
            delta_verified = bool(delta_obj.verified)
        else:
            pixel_ratio = float(outcome.get("pixel_delta_ratio") or 0.0)
            uia_changed = bool(outcome.get("uia_changed", False))
            artifact_ok = bool(outcome.get("artifact_verified", False))
            delta_verified = bool(outcome.get("verified", not should_escalate_zero_delta(
                pixel_ratio,
                threshold=pixel_delta_threshold,
                uia_changed=uia_changed,
                artifact_verified=artifact_ok,
            )))

        escalate = (not delta_verified) or should_escalate_zero_delta(
            pixel_ratio,
            threshold=pixel_delta_threshold,
            uia_changed=uia_changed,
            artifact_verified=artifact_ok,
        )
        attempt_reason = str(outcome.get("reason") or ("delta_verified" if not escalate else "zero_delta_escalation"))
        rec_note = recovery_reason if attempt_idx == 1 else f"zero_delta_from_{escalated_from}" if escalated_from else ""

        receipt = RetryAttemptReceipt(
            attempt_index=attempt_idx,
            gear_used=gear,
            execution_kind=exec_kind,
            pixel_delta_ratio=pixel_ratio,
            delta_verified=not escalate,
            escalated_from=escalated_from,
            recovery_reason=rec_note,
            dispatched=dispatched,
            cost_usd=cost_usd,
            grounding_source=grounding_source,
            reason=attempt_reason,
        )
        attempts.append(receipt)

        if not escalate:
            return RetryEscalationResult(
                success=True,
                paused=False,
                wall_triggered=None,
                gear_used=gear,
                execution_kind=exec_kind,
                pixel_delta_ratio=pixel_ratio,
                attempts=tuple(attempts),
                escalated_from=escalated_from,
                recovery_reason=rec_note,
                cost_usd=total_cost,
                reason=attempt_reason,
            )

        nxt = next_escalation_gear(gear)
        if nxt is None:
            break
        escalated_from = gear
        gear = nxt

    last = attempts[-1]
    return RetryEscalationResult(
        success=False,
        paused=False,
        wall_triggered=None,
        gear_used=last.gear_used,
        execution_kind=last.execution_kind,
        pixel_delta_ratio=last.pixel_delta_ratio,
        attempts=tuple(attempts),
        escalated_from=last.escalated_from,
        recovery_reason="all_escalation_gears_exhausted",
        cost_usd=total_cost,
        reason="zero_delta_after_full_escalation",
    )


@dataclass(frozen=True)
class SessionCheckpointV1:
    """Atomic, resumable session checkpoint schema for Ghost Hands."""

    session_id: str
    goal: str
    step_index: int
    current_gear: str = "gear_0"
    completed_step_receipts: tuple[dict[str, Any], ...] = ()
    retry_history: tuple[dict[str, Any], ...] = ()
    pending_action: dict[str, Any] | None = None
    paused: bool = False
    wall_triggered: str | None = None
    schema_version: str = CHECKPOINT_SCHEMA_VERSION
    updated_at_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize checkpoint into a JSON-safe dictionary."""
        return {
            "schema_version": str(self.schema_version),
            "session_id": str(self.session_id),
            "goal": str(self.goal),
            "step_index": int(self.step_index),
            "current_gear": gear_index_to_name(self.current_gear),
            "completed_step_receipts": [dict(r) for r in self.completed_step_receipts],
            "retry_history": [dict(r) for r in self.retry_history],
            "pending_action": dict(self.pending_action) if isinstance(self.pending_action, Mapping) else None,
            "paused": bool(self.paused),
            "wall_triggered": self.wall_triggered,
            "updated_at_utc": str(self.updated_at_utc),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SessionCheckpointV1:
        """Validate and construct a :class:`SessionCheckpointV1` from a mapping."""
        if not isinstance(raw, Mapping):
            raise TypeError("checkpoint payload must be a mapping")
        schema = str(raw.get("schema_version") or "")
        if schema != CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(f"unsupported checkpoint schema_version: {schema!r}")
        session_id = raw.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("checkpoint requires non-empty string session_id")
        goal = str(raw.get("goal") or "")
        step_index = raw.get("step_index")
        if isinstance(step_index, bool) or not isinstance(step_index, int) or step_index < 0:
            raise ValueError("checkpoint step_index must be a non-negative integer")
        current_gear = gear_index_to_name(raw.get("current_gear", "gear_0"))

        raw_completed = raw.get("completed_step_receipts") or ()
        if not isinstance(raw_completed, Sequence) or isinstance(raw_completed, (str, bytes)):
            raise TypeError("completed_step_receipts must be a sequence")
        completed = tuple(dict(item) for item in raw_completed if isinstance(item, Mapping))

        raw_retries = raw.get("retry_history") or ()
        if not isinstance(raw_retries, Sequence) or isinstance(raw_retries, (str, bytes)):
            raise TypeError("retry_history must be a sequence")
        retries = tuple(dict(item) for item in raw_retries if isinstance(item, Mapping))

        raw_pending = raw.get("pending_action")
        pending = dict(raw_pending) if isinstance(raw_pending, Mapping) else None

        raw_meta = raw.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}

        wall = raw.get("wall_triggered")
        wall_str = str(wall) if isinstance(wall, str) and wall.strip() else None

        return cls(
            schema_version=schema,
            session_id=session_id.strip(),
            goal=goal,
            step_index=step_index,
            current_gear=current_gear,
            completed_step_receipts=completed,
            retry_history=retries,
            pending_action=pending,
            paused=bool(raw.get("paused", False)),
            wall_triggered=wall_str,
            updated_at_utc=str(raw.get("updated_at_utc") or datetime.now(timezone.utc).isoformat()),
            metadata=meta,
        )


def save_session_checkpoint(
    path: Path | str,
    state: SessionCheckpointV1 | Mapping[str, Any],
) -> Path:
    """Atomically persist a session checkpoint via temp-fsync-replace."""
    target = Path(path)
    checkpoint = state if isinstance(state, SessionCheckpointV1) else SessionCheckpointV1.from_mapping(state)
    atomic_write_json(target, checkpoint.to_dict())
    return target


def load_session_checkpoint(path: Path | str) -> SessionCheckpointV1 | None:
    """Load and validate a session checkpoint, returning ``None`` if missing or corrupt."""
    target = Path(path)
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    try:
        return SessionCheckpointV1.from_mapping(raw)
    except (ValueError, TypeError):
        return None


def resume_step_index(checkpoint: SessionCheckpointV1 | None) -> int:
    """Return the exact step index from which a session should resume."""
    if checkpoint is None:
        return 0
    return max(0, int(checkpoint.step_index))
