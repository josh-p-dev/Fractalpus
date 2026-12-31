# cli-only-intentional: reason=w1_1_exorcism_scrub_pending_w2_runtime_wiring expiry=2027-02-28
"""Canon Law 1 Visual Recovery / De-Optimization Loop.

Combines :class:`PixelAssertionGate`, :class:`ModalInterruptDetector`, and
:mod:`fractalpus.ghost_hands.input_purity_gate` so that every recovery action
executes exclusively through genuine OS hardware input events and fails closed
with :class:`InputPurityViolation` (exit code 3) on any banned shortcut/backend
or unverified zero-delta claim.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.ghost_hands.input_purity_gate import (
    InputPurityVerdict,
    InputPurityViolation,
    assert_input_purity,
    verify_input_purity,
)
from fractalpus.ghost_hands.visual_recovery.modal_interrupt_detector import (
    ModalInterruptDetector,
    ModalInterruptVerdict,
)
from fractalpus.ghost_hands.visual_recovery.pixel_assertion_gate import (
    PixelAssertionGate,
    PixelAssertionVerdict,
    VisualDriftTelemetry,
)


@dataclass(frozen=True)
class RecoveryPolicy:
    """Caller-configurable policy for :class:`DeoptRecoveryLoop`."""

    max_recovery_cycles: int = 3
    enable_modal_dismiss: bool = True
    enable_reground: bool = True
    escape_key_fallback: bool = True
    verify_input_purity: bool = True

    def __post_init__(self) -> None:
        if int(self.max_recovery_cycles) < 0:
            raise ValueError("max_recovery_cycles must be >= 0")


@dataclass(frozen=True)
class RecoveryStepReceipt:
    """Telemetry receipt for a single hardware recovery step."""

    cycle: int
    action_kind: str
    pre_capture_sha256: str
    post_capture_sha256: str
    pixel_verdict: PixelAssertionVerdict
    modal_verdict: ModalInterruptVerdict | None
    hardware_events: tuple[dict[str, Any], ...]
    extra_telemetry: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "cycle": self.cycle,
            "action_kind": self.action_kind,
            "pre_capture_sha256": self.pre_capture_sha256,
            "post_capture_sha256": self.post_capture_sha256,
            "pixel_verdict": self.pixel_verdict.to_dict(),
            "modal_verdict": self.modal_verdict.to_dict() if self.modal_verdict is not None else None,
            "hardware_events": list(self.hardware_events),
        }
        if self.extra_telemetry:
            payload["extra_telemetry"] = dict(self.extra_telemetry)
        return payload


@dataclass(frozen=True)
class RecoveryResult:
    """Final outcome of a :class:`DeoptRecoveryLoop` run."""

    recovered: bool
    status: str
    cycles_used: int
    initial_verdict: PixelAssertionVerdict
    final_verdict: PixelAssertionVerdict
    steps: tuple[RecoveryStepReceipt, ...]
    input_purity_verdict: InputPurityVerdict | None
    receipt: dict[str, Any]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "recovered": self.recovered,
            "status": self.status,
            "cycles_used": self.cycles_used,
            "initial_verdict": self.initial_verdict.to_dict(),
            "final_verdict": self.final_verdict.to_dict(),
            "steps": [step.to_dict() for step in self.steps],
            "input_purity_verdict": (
                self.input_purity_verdict.to_dict()
                if self.input_purity_verdict is not None
                else None
            ),
            "receipt": dict(self.receipt),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SeatRecoveryOutcome:
    """Isolated outcome for a single seat in :meth:`DeoptRecoveryLoop.recover_multi_seat`."""

    seat_id: str
    recovered: bool
    status: str
    result: RecoveryResult | None
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "recovered": self.recovered,
            "status": self.status,
            "result": self.result.to_dict() if self.result is not None else None,
            "error": self.error,
        }


def _extract_exec_events_and_extras(
    exec_result: Mapping[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not isinstance(exec_result, Mapping):
        return [], {}
    raw_events = exec_result.get("hardware_events")
    if raw_events is None:
        raw_events = exec_result.get("hardware_input_events")
    events: list[dict[str, Any]] = []
    if isinstance(raw_events, Sequence) and not isinstance(raw_events, (str, bytes)):
        for item in raw_events:
            if isinstance(item, Mapping):
                events.append(dict(item))
    extras: dict[str, Any] = {}
    for k, v in exec_result.items():
        if k not in {"hardware_events", "hardware_input_events"}:
            extras[str(k)] = v
    return events, extras


def _build_purity_receipt(
    *,
    steps: Sequence[RecoveryStepReceipt],
    pre_sha: str,
    post_sha: str,
    pixel_delta: float,
    ok_claim: bool,
) -> dict[str, Any]:
    all_events: list[dict[str, Any]] = []
    preserved_extras: list[dict[str, Any]] = []
    for step in steps:
        all_events.extend(step.hardware_events)
        if step.extra_telemetry:
            preserved_extras.append(dict(step.extra_telemetry))
    receipt: dict[str, Any] = {
        "ok": ok_claim,
        "hardware_input_events": all_events,
        "pre_capture_sha256": pre_sha,
        "post_capture_sha256": post_sha,
        "pixel_delta": pixel_delta,
        "steps": [s.to_dict() for s in steps],
    }
    if preserved_extras:
        receipt["executor_telemetry"] = preserved_extras
        # Surface top-level keys from the latest step so purity scanners see them directly too.
        for k, v in preserved_extras[-1].items():
            if k not in receipt:
                receipt[k] = v
    return receipt


def _extract_reground_target(
    regrounded: Mapping[str, Any],
) -> tuple[
    tuple[int, int] | None,
    tuple[int, int, int, int] | None,
    tuple[int, int] | None,
]:
    roi: tuple[int, int, int, int] | None = None
    raw_roi = regrounded.get("roi") or regrounded.get("bbox_px")
    if isinstance(raw_roi, (list, tuple)) and len(raw_roi) == 4:
        try:
            roi = (int(raw_roi[0]), int(raw_roi[1]), int(raw_roi[2]), int(raw_roi[3]))
        except (TypeError, ValueError):
            roi = None

    click_xy: tuple[int, int] | None = None
    raw_xy = regrounded.get("click_xy") or regrounded.get("center_px")
    if isinstance(raw_xy, (list, tuple)) and len(raw_xy) == 2:
        try:
            click_xy = (int(raw_xy[0]), int(raw_xy[1]))
        except (TypeError, ValueError):
            click_xy = None
    elif roi is not None:
        rx, ry, rw, rh = roi
        click_xy = (rx + rw // 2, ry + rh // 2)

    drag_to_xy: tuple[int, int] | None = None
    raw_drag = regrounded.get("drag_to_xy") or regrounded.get("to_xy")
    if isinstance(raw_drag, (list, tuple)) and len(raw_drag) == 2:
        try:
            drag_to_xy = (int(raw_drag[0]), int(raw_drag[1]))
        except (TypeError, ValueError):
            drag_to_xy = None

    return click_xy, roi, drag_to_xy


class DeoptRecoveryLoop:
    """Closed-loop visual recovery enforcing Canon Law 1 hardware-input purity."""

    def __init__(
        self,
        *,
        pixel_gate: PixelAssertionGate | None = None,
        modal_detector: ModalInterruptDetector | None = None,
        policy: RecoveryPolicy | None = None,
    ) -> None:
        self.pixel_gate = pixel_gate if pixel_gate is not None else PixelAssertionGate()
        self.modal_detector = (
            modal_detector if modal_detector is not None else ModalInterruptDetector()
        )
        self.policy = policy if policy is not None else RecoveryPolicy()

    def recover(
        self,
        *,
        pre_png: bytes,
        post_png: bytes,
        capture_frame: Callable[[], bytes],
        hardware_executor: Callable[[dict[str, Any]], Mapping[str, Any]],
        reground_target: Callable[[bytes, str], Mapping[str, Any] | None] | None = None,
        target_query: str = "",
        target_roi: tuple[int, int, int, int] | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] = (),
        policy: RecoveryPolicy | None = None,
        expected_png: bytes | None = None,
        max_mismatch_ratio: float = 0.02,
        read_uia_metadata: (
            Callable[[], Mapping[str, Any] | Sequence[Mapping[str, Any]] | None] | None
        ) = None,
        seat_id: str | None = None,
    ) -> RecoveryResult:
        """Verify ``pre_png`` -> ``post_png`` and run hardware-only recovery on anomaly."""
        active_policy = policy if policy is not None else self.policy

        drift_telemetry: VisualDriftTelemetry = self.pixel_gate.detect_layout_drift(
            pre_png,
            post_png,
            sensitive_regions=sensitive_regions,
        )

        if expected_png is not None:
            initial_verdict = self.pixel_gate.assert_expected_frame(
                expected_png,
                post_png,
                target_roi=target_roi,
                max_mismatch_ratio=max_mismatch_ratio,
                sensitive_regions=sensitive_regions,
            )
        else:
            initial_verdict = self.pixel_gate.assert_delta(
                pre_png,
                post_png,
                target_roi=target_roi,
                sensitive_regions=sensitive_regions,
            )
        if initial_verdict.ok:
            already_receipt: dict[str, Any] = {
                "ok": True,
                "pre_capture_sha256": initial_verdict.pre_capture_sha256,
                "post_capture_sha256": initial_verdict.post_capture_sha256,
                "pixel_delta": initial_verdict.full_frame_changed_ratio,
                "drift_telemetry": drift_telemetry.to_dict(),
            }
            if seat_id is not None:
                already_receipt["seat_id"] = seat_id
            return RecoveryResult(
                recovered=True,
                status="already_passed",
                cycles_used=0,
                initial_verdict=initial_verdict,
                final_verdict=initial_verdict,
                steps=(),
                input_purity_verdict=None,
                receipt=already_receipt,
                reason="initial pixel assertion passed; no recovery needed",
            )

        seen_shas: set[str] = {
            initial_verdict.pre_capture_sha256,
            initial_verdict.post_capture_sha256,
        }
        current_frame = post_png
        current_roi = target_roi
        last_verdict = initial_verdict
        steps: list[RecoveryStepReceipt] = []
        cycles_used = 0
        final_status = "exhausted"
        final_reason = f"recovery exhausted after {active_policy.max_recovery_cycles} cycles"

        for cycle in range(1, active_policy.max_recovery_cycles + 1):
            cycles_used = cycle
            progressed_in_cycle = False

            # Step A: Check for blocking modal / popup interrupt and dismiss via hardware input
            if active_policy.enable_modal_dismiss:
                uia_metadata = read_uia_metadata() if read_uia_metadata is not None else None
                modal_verdict = self.modal_detector.detect(
                    current_frame,
                    sensitive_regions=sensitive_regions,
                    pre_png=pre_png,
                    context_hint=target_query,
                    uia_metadata=uia_metadata,
                )
                if modal_verdict.interrupted:
                    dismiss_spec: dict[str, Any] | None = None
                    action_kind = "modal_dismiss_escape"
                    if modal_verdict.dismiss_box_px is not None:
                        dx, dy, dw, dh = modal_verdict.dismiss_box_px
                        cx, cy = dx + dw // 2, dy + dh // 2
                        action_kind = "modal_dismiss_click"
                        dismiss_spec = {
                            "action": action_kind,
                            "kind": "mouse_click",
                            "x": cx,
                            "y": cy,
                            "bbox_px": modal_verdict.dismiss_box_px,
                            "modal_kind": modal_verdict.modal_kind,
                        }
                    elif active_policy.escape_key_fallback:
                        action_kind = "modal_dismiss_escape"
                        dismiss_spec = {
                            "action": action_kind,
                            "kind": "key_press",
                            "key": "Escape",
                            "modal_kind": modal_verdict.modal_kind,
                        }

                    if dismiss_spec is not None:
                        exec_res = hardware_executor(dismiss_spec)
                        events, extras = _extract_exec_events_and_extras(exec_res)
                        post_dismiss_frame = capture_frame()
                        dismiss_verdict = self.pixel_gate.assert_delta(
                            current_frame,
                            post_dismiss_frame,
                            target_roi=None,
                            sensitive_regions=sensitive_regions,
                        )
                        steps.append(
                            RecoveryStepReceipt(
                                cycle=cycle,
                                action_kind=action_kind,
                                pre_capture_sha256=dismiss_verdict.pre_capture_sha256,
                                post_capture_sha256=dismiss_verdict.post_capture_sha256,
                                pixel_verdict=dismiss_verdict,
                                modal_verdict=modal_verdict,
                                hardware_events=tuple(events),
                                extra_telemetry=extras,
                            )
                        )
                        if active_policy.verify_input_purity:
                            step_receipt = _build_purity_receipt(
                                steps=steps,
                                pre_sha=dismiss_verdict.pre_capture_sha256,
                                post_sha=dismiss_verdict.post_capture_sha256,
                                pixel_delta=dismiss_verdict.full_frame_changed_ratio,
                                ok_claim=dismiss_verdict.ok,
                            )
                            assert_input_purity(step_receipt)

                        clearance_verdict = self.modal_detector.detect(
                            post_dismiss_frame,
                            sensitive_regions=sensitive_regions,
                            pre_png=current_frame,
                            context_hint=target_query,
                        )
                        current_frame = post_dismiss_frame
                        last_verdict = dismiss_verdict
                        progressed_in_cycle = True

                        if clearance_verdict.interrupted:
                            if dismiss_verdict.post_capture_sha256 in seen_shas:
                                final_status = "cycle_detected"
                                final_reason = (
                                    "modal remained after dismiss and frame SHA-256 repeated"
                                )
                                break
                            seen_shas.add(dismiss_verdict.post_capture_sha256)
                            continue

                        seen_shas.add(dismiss_verdict.post_capture_sha256)

            # Step B: Reground displaced/missed target and execute hardware action
            if active_policy.enable_reground and reground_target is not None:
                regrounded = reground_target(current_frame, target_query)
                if not isinstance(regrounded, Mapping) or not regrounded:
                    final_status = "no_reground_target"
                    final_reason = "reground_target returned no updated coordinates"
                    break

                click_xy, updated_roi, drag_to_xy = _extract_reground_target(regrounded)
                if updated_roi is not None:
                    current_roi = updated_roi
                if click_xy is None:
                    final_status = "no_reground_target"
                    final_reason = "reground_target did not provide click_xy or bbox_px"
                    break

                if drag_to_xy is not None:
                    action_kind = "reground_drag"
                    action_spec: dict[str, Any] = {
                        "action": action_kind,
                        "kind": "mouse_drag",
                        "from_xy": click_xy,
                        "to_xy": drag_to_xy,
                        "target_query": target_query,
                        "target_roi": current_roi,
                    }
                else:
                    action_kind = "reground_click"
                    action_spec = {
                        "action": action_kind,
                        "kind": "mouse_click",
                        "x": click_xy[0],
                        "y": click_xy[1],
                        "sequence": ["mouse_move", "mouse_click"],
                        "target_query": target_query,
                        "target_roi": current_roi,
                    }

                exec_res = hardware_executor(action_spec)
                events, extras = _extract_exec_events_and_extras(exec_res)
                post_action_frame = capture_frame()
                if expected_png is not None:
                    action_delta = self.pixel_gate.assert_delta(
                        current_frame,
                        post_action_frame,
                        target_roi=current_roi,
                        sensitive_regions=sensitive_regions,
                    )
                    step_verdict = self.pixel_gate.assert_expected_frame(
                        expected_png,
                        post_action_frame,
                        target_roi=current_roi,
                        max_mismatch_ratio=max_mismatch_ratio,
                        sensitive_regions=sensitive_regions,
                    )
                    purity_pre_sha = action_delta.pre_capture_sha256
                    purity_post_sha = action_delta.post_capture_sha256
                    purity_pixel_delta = action_delta.full_frame_changed_ratio
                else:
                    step_verdict = self.pixel_gate.assert_delta(
                        current_frame,
                        post_action_frame,
                        target_roi=current_roi,
                        sensitive_regions=sensitive_regions,
                    )
                    purity_pre_sha = step_verdict.pre_capture_sha256
                    purity_post_sha = step_verdict.post_capture_sha256
                    purity_pixel_delta = step_verdict.full_frame_changed_ratio
                steps.append(
                    RecoveryStepReceipt(
                        cycle=cycle,
                        action_kind=action_kind,
                        pre_capture_sha256=purity_pre_sha,
                        post_capture_sha256=purity_post_sha,
                        pixel_verdict=step_verdict,
                        modal_verdict=None,
                        hardware_events=tuple(events),
                        extra_telemetry=extras,
                    )
                )

                receipt = _build_purity_receipt(
                    steps=steps,
                    pre_sha=purity_pre_sha,
                    post_sha=purity_post_sha,
                    pixel_delta=purity_pixel_delta,
                    ok_claim=step_verdict.ok,
                )
                receipt["drift_telemetry"] = drift_telemetry.to_dict()
                if seat_id is not None:
                    receipt["seat_id"] = seat_id
                purity_verdict: InputPurityVerdict | None = None
                if active_policy.verify_input_purity:
                    purity_verdict = assert_input_purity(receipt)
                else:
                    purity_verdict = verify_input_purity(receipt)

                last_verdict = step_verdict
                if step_verdict.ok:
                    return RecoveryResult(
                        recovered=True,
                        status="recovered",
                        cycles_used=cycle,
                        initial_verdict=initial_verdict,
                        final_verdict=step_verdict,
                        steps=tuple(steps),
                        input_purity_verdict=purity_verdict,
                        receipt=receipt,
                        reason=f"recovered on cycle {cycle} via {action_kind}",
                    )

                if step_verdict.post_capture_sha256 in seen_shas:
                    final_status = "cycle_detected"
                    final_reason = (
                        f"frame SHA-256 {step_verdict.post_capture_sha256[:12]} repeated "
                        f"on cycle {cycle}; breaking unproductive recovery loop"
                    )
                    break

                seen_shas.add(step_verdict.post_capture_sha256)
                current_frame = post_action_frame
                progressed_in_cycle = True

            if not progressed_in_cycle:
                break

        final_receipt = _build_purity_receipt(
            steps=steps,
            pre_sha=last_verdict.pre_capture_sha256,
            post_sha=last_verdict.post_capture_sha256,
            pixel_delta=last_verdict.full_frame_changed_ratio,
            ok_claim=False,
        )
        final_receipt["drift_telemetry"] = drift_telemetry.to_dict()
        if seat_id is not None:
            final_receipt["seat_id"] = seat_id
        final_purity: InputPurityVerdict | None = None
        if steps:
            if active_policy.verify_input_purity:
                final_purity = assert_input_purity(final_receipt)
            else:
                final_purity = verify_input_purity(final_receipt)

        return RecoveryResult(
            recovered=False,
            status=final_status,
            cycles_used=cycles_used,
            initial_verdict=initial_verdict,
            final_verdict=last_verdict,
            steps=tuple(steps),
            input_purity_verdict=final_purity,
            receipt=final_receipt,
            reason=final_reason,
        )

    def recover_multi_seat(
        self,
        seat_tasks: Sequence[Mapping[str, Any]],
    ) -> list[SeatRecoveryOutcome]:
        """Run :meth:`recover` across all ``seat_tasks`` with non-halting seat isolation."""
        outcomes: list[SeatRecoveryOutcome] = []
        for idx, task in enumerate(seat_tasks):
            seat_id = str(task.get("seat_id") or f"seat-{idx + 1}")
            kwargs = dict(task)
            kwargs["seat_id"] = seat_id
            try:
                result = self.recover(**kwargs)
                outcomes.append(
                    SeatRecoveryOutcome(
                        seat_id=seat_id,
                        recovered=result.recovered,
                        status=result.status,
                        result=result,
                        error=None,
                    )
                )
            except InputPurityViolation as exc:
                outcomes.append(
                    SeatRecoveryOutcome(
                        seat_id=seat_id,
                        recovered=False,
                        status="input_purity_violation",
                        result=None,
                        error=str(exc),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                outcomes.append(
                    SeatRecoveryOutcome(
                        seat_id=seat_id,
                        recovered=False,
                        status="seat_error",
                        result=None,
                        error=str(exc),
                    )
                )
        return outcomes


__all__ = [
    "DeoptRecoveryLoop",
    "InputPurityVerdict",
    "InputPurityViolation",
    "RecoveryPolicy",
    "RecoveryResult",
    "RecoveryStepReceipt",
    "SeatRecoveryOutcome",
]
