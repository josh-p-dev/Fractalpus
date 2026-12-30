"""Typed exception hierarchy and predicates for the Computer Use Layer (Ghost Hands)."""

from __future__ import annotations

import os
import threading
import time
from typing import Any

_EMIT_GUARD = threading.local()


def _emit_error_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    latency_ms: float = 0.0,
    ops_dir: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if getattr(_EMIT_GUARD, "active", False):
        return None
    _EMIT_GUARD.active = True
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        organ_id = "fractalpus.ghost_hands.errors"
        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        contract = {
            "schema_version": "DecisionContractV1",
            "producer_id": organ_id,
            "identified_consumer": consumer_id,
            "activation_mechanism": activation_mechanism,
            "default_on": True,
        }
        effect = {
            "schema_version": "DecisionEffectV1",
            "producer_id": organ_id,
            "claimed_state": "EFFECTIVE" if effective else "INVOKED",
            "provenance": "live_execution",
            "crash_count": 1 if crashed else 0,
            "behavioral_delta": {
                "changed": bool(effective),
                "before": str(before),
                "after": str(after),
                "receipt_id": str(receipt_id),
            },
        }
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            latency_ms=float(latency_ms),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None
    finally:
        _EMIT_GUARD.active = False


class GhostHandsError(RuntimeError):
    """Base exception for all Computer Use Layer errors."""

    code: str = "ghost_hands_error"
    retryable: bool = False
    terminal: bool = False

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code: str = code if code is not None else self.__class__.code
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        _emit_error_decision_effect(
            action="GhostHandsError.__init__",
            consumer_id="ghost_hands.error_handler.exception_consumer",
            activation_mechanism="fractalpus/ghost_hands/errors.py:GhostHandsError.__init__",
            before="unclassified_failure",
            after=f"classified:{self.code}",
            receipt_id=f"ghost_hands_err:{self.code}",
            effective=True,
        )


class RetryableUIError(GhostHandsError):
    """UI error that may succeed if the observation or action is retried."""

    code: str = "retryable_ui_error"
    retryable: bool = True
    terminal: bool = False


class StaleLocatorError(RetryableUIError):
    """Raised when a referenced UI element locator is no longer valid."""

    code: str = "stale_locator"


class TransientUIError(RetryableUIError):
    """Raised for temporary UI state or timing failures."""

    code: str = "transient_ui_error"


class TerminalUIError(GhostHandsError):
    """UI error that cannot be resolved by retrying the same action."""

    code: str = "terminal_ui_error"
    retryable: bool = False
    terminal: bool = True


class AuthGateError(TerminalUIError):
    """Raised when an operation is blocked by an authentication requirement."""

    code: str = "auth_gate"


class BlockedOriginError(TerminalUIError):
    """Raised when an operation targets a disallowed or blocked origin."""

    code: str = "blocked_origin"


class PermissionDeniedError(TerminalUIError):
    """Raised when an operation lacks required authorization or permission."""

    code: str = "permission_denied"


class KillSwitchError(TerminalUIError):
    """Raised when the Ghost Hands kill switch is engaged and halts execution."""

    code: str = "kill_switch"


class BudgetExhaustedError(GhostHandsError):
    """Raised when an execution or paid-tier budget has been exhausted."""

    code: str = "budget_exhausted"
    retryable: bool = False
    terminal: bool = False
    blocks_paid_tier_only: bool = True


class BridgeError(GhostHandsError):
    """Base exception for transport and framing errors in the Ghost Hands bridge."""

    code: str = "bridge_error"


class BridgeFrameSizeError(BridgeError):
    """Raised when a bridge message frame exceeds the permitted size limit."""

    code: str = "bridge_frame_size"


class BridgeBackpressureError(BridgeError):
    """Raised when the bridge queue or transport applies backpressure."""

    code: str = "bridge_backpressure"


def is_terminal_error(exc: BaseException) -> bool:
    """Return True if *exc* is a terminal Ghost Hands error."""
    t0 = time.perf_counter()
    matched = isinstance(exc, GhostHandsError) and bool(exc.terminal)
    _emit_error_decision_effect(
        action="is_terminal_error",
        consumer_id="ghost_hands.error_handler.retry_policy_consumer",
        activation_mechanism="fractalpus/ghost_hands/errors.py:is_terminal_error",
        before="exception_received",
        after=f"terminal:{matched}:{getattr(exc, 'code', type(exc).__name__)}",
        receipt_id=f"is_terminal_error:{type(exc).__name__}:{matched}",
        effective=matched,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )
    return matched


def is_retryable_error(exc: BaseException) -> bool:
    """Return True if *exc* is a retryable Ghost Hands error."""
    t0 = time.perf_counter()
    matched = isinstance(exc, GhostHandsError) and bool(exc.retryable)
    _emit_error_decision_effect(
        action="is_retryable_error",
        consumer_id="ghost_hands.error_handler.retry_policy_consumer",
        activation_mechanism="fractalpus/ghost_hands/errors.py:is_retryable_error",
        before="exception_received",
        after=f"retryable:{matched}:{getattr(exc, 'code', type(exc).__name__)}",
        receipt_id=f"is_retryable_error:{type(exc).__name__}:{matched}",
        effective=matched,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )
    return matched


def is_budget_error(exc: BaseException) -> bool:
    """Return True if *exc* is a :class:`BudgetExhaustedError`."""
    t0 = time.perf_counter()
    matched = isinstance(exc, BudgetExhaustedError)
    _emit_error_decision_effect(
        action="is_budget_error",
        consumer_id="ghost_hands.error_handler.retry_policy_consumer",
        activation_mechanism="fractalpus/ghost_hands/errors.py:is_budget_error",
        before="exception_received",
        after=f"budget:{matched}:{getattr(exc, 'code', type(exc).__name__)}",
        receipt_id=f"is_budget_error:{type(exc).__name__}:{matched}",
        effective=matched,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )
    return matched


__all__ = [
    "GhostHandsError",
    "RetryableUIError",
    "StaleLocatorError",
    "TransientUIError",
    "TerminalUIError",
    "AuthGateError",
    "BlockedOriginError",
    "PermissionDeniedError",
    "KillSwitchError",
    "BudgetExhaustedError",
    "BridgeError",
    "BridgeFrameSizeError",
    "BridgeBackpressureError",
    "is_terminal_error",
    "is_retryable_error",
    "is_budget_error",
]
