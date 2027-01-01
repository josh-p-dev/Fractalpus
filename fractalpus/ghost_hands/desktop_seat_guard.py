"""Live virtual-desktop seat lifecycle & Canon Law 1 hardware-action guard.

Pure Python stdlib module enforcing:
1. Isolated virtual-desktop seat allocation (rejecting host Desktop 1 targeting)
   and strict seat lifecycle transitions.
2. Canon Law 1 hardware-input enforcement: fail closed on bypass actions/drivers,
   enforce read-only AX/UIA perception, and validate finite hardware coordinates.
3. Structured, serializable ``SeatGuardDecision`` audit records with injectable clock.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.focus_human_yield_crucible import (
    FocusHumanYieldGateResult,
    HumanInterruptSignal,
    WindowFocusSnapshot,
    evaluate_focus_human_yield_gate,
)
from fractalpus.ghost_hands.seat_boundary_verifier import verify_seat_boundary

SEAT_STATE_UNINITIALIZED = "uninitialized"
SEAT_STATE_ACTIVE = "active"
SEAT_STATE_PAUSED_HUMAN_YIELD = "paused_human_yield"
SEAT_STATE_RELEASED = "released"
SEAT_STATE_FAULTED = "faulted"

VALID_SEAT_STATES: frozenset[str] = frozenset(
    {
        SEAT_STATE_UNINITIALIZED,
        SEAT_STATE_ACTIVE,
        SEAT_STATE_PAUSED_HUMAN_YIELD,
        SEAT_STATE_RELEASED,
        SEAT_STATE_FAULTED,
    }
)

VALID_SEAT_TRANSITIONS: dict[str, frozenset[str]] = {
    SEAT_STATE_UNINITIALIZED: frozenset({SEAT_STATE_ACTIVE, SEAT_STATE_FAULTED}),
    SEAT_STATE_ACTIVE: frozenset(
        {
            SEAT_STATE_PAUSED_HUMAN_YIELD,
            SEAT_STATE_RELEASED,
            SEAT_STATE_FAULTED,
        }
    ),
    SEAT_STATE_PAUSED_HUMAN_YIELD: frozenset(
        {
            SEAT_STATE_ACTIVE,
            SEAT_STATE_RELEASED,
            SEAT_STATE_FAULTED,
        }
    ),
    SEAT_STATE_RELEASED: frozenset(),
    SEAT_STATE_FAULTED: frozenset(),
}

FORBIDDEN_BYPASS_ACTIONS: frozenset[str] = frozenset(
    {
        "cdp_js",
        "runtime_evaluate",
        "wm_settext",
        "cli_bypass",
        "api_bypass",
        "script_inject",
        "osc_bypass",
        "rpc_bypass",
        "ax_write",
        "uia_write",
        "dom_inject",
        "eval_js",
        "bpy",
        "headless_background",
        "headless_renderproject",
        "fluidsynth",
        "urllib",
        "curl",
    }
)

FORBIDDEN_AX_WRITE_KEYS: frozenset[str] = frozenset(
    {
        "write",
        "allow_write",
        "mutate",
        "set_value",
        "set_text",
        "invoke_write",
        "ax_write",
        "uia_write",
        "dom_inject",
    }
)

SUPPORTED_INPUT_KINDS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_down",
        "mouse_up",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "text_type",
    }
)

_NORMALIZE_RE = re.compile(r"[^a-z0-9_]+")


def normalize_token(value: str) -> str:
    """Lowercase and collapse non-alphanumeric characters to underscores."""
    return _NORMALIZE_RE.sub("_", value.strip().lower()).strip("_")


def find_forbidden_bypass(raw_value: str) -> str | None:
    """Return the matched forbidden bypass token if present, else ``None``."""
    normalized = normalize_token(raw_value)
    compact = normalized.replace("_", "")
    for forbidden in FORBIDDEN_BYPASS_ACTIONS:
        if forbidden in normalized or forbidden.replace("_", "") in compact:
            return forbidden
    return None


@dataclass(frozen=True)
class SeatGuardDecision:
    """Immutable audit decision produced by ``DesktopSeatGuard`` checks."""

    allowed: bool
    reason_code: str
    message: str
    seat_id: str
    state: str
    desktop_index: int | None
    timestamp: float
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize decision into a JSON-safe dictionary."""
        return {
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "message": self.message,
            "seat_id": self.seat_id,
            "state": self.state,
            "desktop_index": self.desktop_index,
            "timestamp": self.timestamp,
            "details": dict(self.details),
        }


def _is_valid_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


class DesktopSeatGuard:
    """Enforces virtual-desktop seat isolation, lifecycle, and Canon Law 1."""

    def __init__(
        self,
        seat_id: str,
        *,
        desktop_index: int | None = None,
        require_isolated_desktop: bool = True,
        clock: Callable[[], float] = time.time,
        initial_state: str = SEAT_STATE_UNINITIALIZED,
    ) -> None:
        if initial_state not in VALID_SEAT_STATES:
            raise ValueError(
                f"Invalid initial_state '{initial_state}'. "
                f"Valid: {sorted(VALID_SEAT_STATES)}."
            )
        self.seat_id = seat_id
        self.desktop_index = desktop_index
        self.require_isolated_desktop = bool(require_isolated_desktop)
        self._clock = clock
        self._state = initial_state

    @property
    def state(self) -> str:
        """Current seat lifecycle state."""
        return self._state

    def _decide(
        self,
        *,
        allowed: bool,
        reason_code: str,
        message: str,
        desktop_index: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> SeatGuardDecision:
        effective_desktop = self.desktop_index if desktop_index is None else desktop_index
        return SeatGuardDecision(
            allowed=allowed,
            reason_code=reason_code,
            message=message,
            seat_id=self.seat_id,
            state=self._state,
            desktop_index=effective_desktop,
            timestamp=float(self._clock()),
            details=dict(details) if details else {},
        )

    def validate_desktop_index(
        self,
        desktop_index: Any,
        *,
        allow_desktop_1_focus_steal: bool = False,
    ) -> SeatGuardDecision:
        """Reject Desktop 1 targeting when an isolated virtual desktop >= 2 is required."""
        if allow_desktop_1_focus_steal:
            return self._decide(
                allowed=False,
                reason_code="DESKTOP_1_FOCUS_STEAL_FORBIDDEN",
                message="allow_desktop_1_focus_steal=True is forbidden; Desktop 1 is always protected.",
            )
        if not _is_valid_number(desktop_index) or isinstance(desktop_index, float):
            return self._decide(
                allowed=False,
                reason_code="INVALID_DESKTOP_INDEX",
                message=f"desktop_index must be a non-bool integer (got {desktop_index!r}).",
            )
        idx = int(desktop_index)
        if self.require_isolated_desktop and idx < 2:
            return self._decide(
                allowed=False,
                reason_code="DESKTOP_1_ISOLATION_VIOLATION",
                message=f"desktop_index must be >= 2 to protect host Desktop 1 (got {idx}).",
                desktop_index=idx,
            )
        return self._decide(
            allowed=True,
            reason_code="OK",
            message=f"Virtual desktop index {idx} satisfies isolation policy.",
            desktop_index=idx,
        )

    def transition(self, next_state: str, *, reason: str = "") -> SeatGuardDecision:
        """Validate and apply a seat lifecycle state transition."""
        if next_state not in VALID_SEAT_STATES:
            return self._decide(
                allowed=False,
                reason_code="UNKNOWN_SEAT_STATE",
                message=f"Unknown target seat state '{next_state}'.",
                details={"current_state": self._state, "target_state": next_state},
            )
        allowed_targets = VALID_SEAT_TRANSITIONS.get(self._state, frozenset())
        if next_state not in allowed_targets:
            return self._decide(
                allowed=False,
                reason_code="INVALID_STATE_TRANSITION",
                message=f"Cannot transition seat '{self.seat_id}' from '{self._state}' to '{next_state}'.",
                details={
                    "current_state": self._state,
                    "target_state": next_state,
                    "reason": reason,
                },
            )
        previous_state = self._state
        self._state = next_state
        return self._decide(
            allowed=True,
            reason_code="OK",
            message=f"Transitioned seat '{self.seat_id}' from '{previous_state}' to '{next_state}'.",
            details={
                "previous_state": previous_state,
                "current_state": self._state,
                "reason": reason,
            },
        )

    def check_ax_read_only(
        self,
        *,
        allow_write: bool = False,
        mutate: bool = False,
        extra_kwargs: dict[str, Any] | None = None,
    ) -> SeatGuardDecision:
        """Verify AX/UIA perception is strictly read-only."""
        if self._state == SEAT_STATE_RELEASED:
            return self._decide(
                allowed=False,
                reason_code="USE_AFTER_RELEASE",
                message=f"Seat '{self.seat_id}' is already released.",
            )
        if allow_write:
            return self._decide(
                allowed=False,
                reason_code="AX_WRITE_FORBIDDEN",
                message="read_ax_tree forbids allow_write=True.",
            )
        if mutate:
            return self._decide(
                allowed=False,
                reason_code="AX_WRITE_FORBIDDEN",
                message="read_ax_tree forbids mutate=True.",
            )
        if extra_kwargs:
            for key, value in extra_kwargs.items():
                key_norm = normalize_token(str(key))
                if key_norm in FORBIDDEN_AX_WRITE_KEYS and bool(value):
                    return self._decide(
                        allowed=False,
                        reason_code="AX_WRITE_FORBIDDEN",
                        message=f"read_ax_tree forbids write/mutation argument '{key}'.",
                        details={"key": str(key)},
                    )
                matched = find_forbidden_bypass(str(key))
                if matched is not None:
                    return self._decide(
                        allowed=False,
                        reason_code="FORBIDDEN_BYPASS_ACTION",
                        message=f"Forbidden bypass key '{key}' rejected in read_ax_tree.",
                        details={"matched": matched},
                    )
                if isinstance(value, str):
                    matched_val = find_forbidden_bypass(value)
                    if matched_val is not None:
                        return self._decide(
                            allowed=False,
                            reason_code="FORBIDDEN_BYPASS_ACTION",
                            message=f"Forbidden bypass value '{value}' rejected in read_ax_tree.",
                            details={"matched": matched_val},
                        )
        return self._decide(
            allowed=True,
            reason_code="OK",
            message="AX/UIA perception verified read-only.",
        )

    def _check_metadata(self, metadata: dict[str, Any], *, context: str) -> SeatGuardDecision | None:
        for key, value in metadata.items():
            matched_key = find_forbidden_bypass(str(key))
            if matched_key is not None:
                return self._decide(
                    allowed=False,
                    reason_code="FORBIDDEN_BYPASS_ACTION",
                    message=f"Forbidden bypass key '{key}' rejected in {context}.",
                    details={"matched": matched_key, "context": context},
                )
            if isinstance(value, str):
                matched_val = find_forbidden_bypass(value)
                if matched_val is not None:
                    return self._decide(
                        allowed=False,
                        reason_code="FORBIDDEN_BYPASS_ACTION",
                        message=f"Forbidden bypass value '{value}' rejected in {context}.",
                        details={"matched": matched_val, "context": context},
                    )
            elif isinstance(value, dict):
                nested = self._check_metadata(value, context=context)
                if nested is not None:
                    return nested
        return None

    def check_hardware_action(
        self,
        kind: str,
        *,
        x: Any = None,
        y: Any = None,
        end_x: Any = None,
        end_y: Any = None,
        delta_y: Any = 0,
        screen_width: Any = None,
        screen_height: Any = None,
        metadata: dict[str, Any] | None = None,
        target_window_id: Any = None,
        target_seat_id: str | None = None,
        target_desktop_index: Any = None,
        require_window_ownership: bool = False,
        boundary_receipt_path: Path | str | None = None,
    ) -> SeatGuardDecision:
        """Validate a hardware input action against lifecycle and Canon Law 1."""
        if self._state == SEAT_STATE_RELEASED:
            return self._decide(
                allowed=False,
                reason_code="USE_AFTER_RELEASE",
                message=f"Seat '{self.seat_id}' is already released.",
            )
        if self._state == SEAT_STATE_FAULTED:
            return self._decide(
                allowed=False,
                reason_code="SEAT_FAULTED",
                message=f"Seat '{self.seat_id}' is faulted and cannot accept hardware input.",
            )
        matched_kind = find_forbidden_bypass(str(kind))
        if matched_kind is not None:
            return self._decide(
                allowed=False,
                reason_code="FORBIDDEN_BYPASS_ACTION",
                message=f"Forbidden bypass action '{kind}' rejected (matched '{matched_kind}').",
                details={"kind": str(kind), "matched": matched_kind},
            )
        if metadata:
            meta_decision = self._check_metadata(metadata, context="send_hardware_input.metadata")
            if meta_decision is not None:
                return meta_decision
        normalized_kind = normalize_token(str(kind))
        if normalized_kind not in SUPPORTED_INPUT_KINDS:
            return self._decide(
                allowed=False,
                reason_code="UNSUPPORTED_INPUT_KIND",
                message=f"Unsupported or forbidden hardware input event kind '{kind}'.",
                details={"kind": str(kind)},
            )
        for name, val in (
            ("x", x),
            ("y", y),
            ("end_x", end_x),
            ("end_y", end_y),
            ("delta_y", delta_y),
        ):
            if val is not None and not _is_valid_number(val):
                return self._decide(
                    allowed=False,
                    reason_code="INVALID_COORDINATE",
                    message=f"Parameter '{name}' must be a finite non-bool number (got {val!r}).",
                    details={"field": name},
                )
        for name, dim in (("screen_width", screen_width), ("screen_height", screen_height)):
            if dim is not None and (not _is_valid_number(dim) or float(dim) <= 0):
                return self._decide(
                    allowed=False,
                    reason_code="INVALID_SCREEN_DIMENSION",
                    message=f"'{name}' must be a positive finite non-bool number (got {dim!r}).",
                    details={"field": name},
                )
        if (
            require_window_ownership
            or target_window_id is not None
            or target_seat_id is not None
            or target_desktop_index is not None
            or boundary_receipt_path is not None
        ):
            boundary_verdict = verify_seat_boundary(
                leased_seat_id=self.seat_id,
                leased_desktop_index=self.desktop_index,
                target_window_id=target_window_id,
                target_seat_id=target_seat_id,
                target_desktop_index=target_desktop_index,
                require_isolated_desktop=self.require_isolated_desktop,
                require_window_id=require_window_ownership,
                action_kind=normalized_kind,
                receipt_path=boundary_receipt_path,
                clock=self._clock,
            )
            if not boundary_verdict.allowed:
                return self._decide(
                    allowed=False,
                    reason_code=boundary_verdict.reason_code,
                    message=boundary_verdict.message,
                    desktop_index=boundary_verdict.target_desktop_index,
                    details=boundary_verdict.to_dict(),
                )
        return self._decide(
            allowed=True,
            reason_code="OK",
            message=f"Hardware input '{normalized_kind}' permitted.",
            details={"kind": normalized_kind},
        )

    def check_focus_human_yield_gate(
        self,
        *,
        expected_window: WindowFocusSnapshot,
        observed_window: WindowFocusSnapshot | None,
        action_kind: str,
        human_signal: HumanInterruptSignal | None = None,
        driver: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> FocusHumanYieldGateResult:
        """Evaluate window-focus and human-yield gate, pausing seat on human interrupt."""
        result = evaluate_focus_human_yield_gate(
            expected_window=expected_window,
            observed_window=observed_window,
            action_kind=action_kind,
            human_signal=human_signal,
            driver=driver,
            metadata=metadata,
            seat_state=self._state,
            clock=self._clock,
        )
        if (
            result.target_seat_state == SEAT_STATE_PAUSED_HUMAN_YIELD
            and self._state == SEAT_STATE_ACTIVE
        ):
            self.transition(SEAT_STATE_PAUSED_HUMAN_YIELD, reason=result.reason_code)
        return result


__all__ = [
    "FORBIDDEN_AX_WRITE_KEYS",
    "FORBIDDEN_BYPASS_ACTIONS",
    "SEAT_STATE_ACTIVE",
    "SEAT_STATE_FAULTED",
    "SEAT_STATE_PAUSED_HUMAN_YIELD",
    "SEAT_STATE_RELEASED",
    "SEAT_STATE_UNINITIALIZED",
    "SUPPORTED_INPUT_KINDS",
    "VALID_SEAT_STATES",
    "VALID_SEAT_TRANSITIONS",
    "DesktopSeatGuard",
    "SeatGuardDecision",
    "find_forbidden_bypass",
    "normalize_token",
]
