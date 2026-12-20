"""Typed exception hierarchy and predicates for the Computer Use Layer (CUL)."""

from __future__ import annotations

from typing import Any


class CulError(RuntimeError):
    """Base exception for all Computer Use Layer errors."""

    code: str = "cul_error"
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


class RetryableUIError(CulError):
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


class TerminalUIError(CulError):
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
    """Raised when the CUL kill switch is engaged and halts execution."""

    code: str = "kill_switch"


class BudgetExhaustedError(CulError):
    """Raised when an execution or paid-tier budget has been exhausted."""

    code: str = "budget_exhausted"
    retryable: bool = False
    terminal: bool = False
    blocks_paid_tier_only: bool = True


class BridgeError(CulError):
    """Base exception for transport and framing errors in the CUL bridge."""

    code: str = "bridge_error"


class BridgeFrameSizeError(BridgeError):
    """Raised when a bridge message frame exceeds the permitted size limit."""

    code: str = "bridge_frame_size"


class BridgeBackpressureError(BridgeError):
    """Raised when the bridge queue or transport applies backpressure."""

    code: str = "bridge_backpressure"


def is_terminal_error(exc: BaseException) -> bool:
    """Return True if *exc* is a terminal CUL error."""
    return isinstance(exc, CulError) and bool(exc.terminal)


def is_retryable_error(exc: BaseException) -> bool:
    """Return True if *exc* is a retryable CUL error."""
    return isinstance(exc, CulError) and bool(exc.retryable)


def is_budget_error(exc: BaseException) -> bool:
    """Return True if *exc* is a :class:`BudgetExhaustedError`."""
    return isinstance(exc, BudgetExhaustedError)


__all__ = [
    "CulError",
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
