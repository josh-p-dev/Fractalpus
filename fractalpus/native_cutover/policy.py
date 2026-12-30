"""Single source of truth (SSOT) for native Blood dispatch policy.

Pure Python 3.10+ standard library only; zero heavy imports so ultra-fast
hot-path callers (e.g., ``cli_native_portal.py`` and isolated ``python -I -B``
subprocesses) can load this module directly without pulling in manager or
manifest graphs.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

EXIT_NOT_YET_LINKED: int = 78
NATIVE_BIN_ENV: str = "FRACTALPUS_NATIVE_BIN"
NATIVE_DISABLE_ENV: str = "FRACTALPUS_DISABLE_NATIVE_BLOOD"
NATIVE_FIRST_ENV: str = "FRACTALPUS_NATIVE_FIRST"
DEFAULT_OPT_OUT_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
DEFAULT_OPT_OUT_FALSY: frozenset[str] = frozenset({"0", "false", "no", "off"})
DEFAULT_ON_CUTOVER_TARGETS: frozenset[str] = frozenset({"bus", "autopilot", "hooks"})


@dataclass(frozen=True)
class NativeGateDecision:
    """Decision returned by :func:`evaluate_native_dispatch_gate`."""

    allow_native: bool
    reason: str
    tampered: bool = False


@dataclass(frozen=True)
class NativeProcessOutcome:
    """Classification returned by :func:`classify_native_process_outcome`."""

    used_native: bool
    should_fallback: bool
    reason: str
    record_cb_failure: bool = False
    trip_breaker: bool = False


def is_native_blood_disabled(
    env: Mapping[str, str] | None = None,
    *,
    disable_native: bool = False,
) -> bool:
    """Return ``True`` when native Blood dispatch is explicitly disabled."""
    if disable_native:
        return True
    env_map = os.environ if env is None else env
    raw = env_map.get(NATIVE_DISABLE_ENV, "")
    return isinstance(raw, str) and raw.strip().lower() in DEFAULT_OPT_OUT_TRUTHY


def is_native_first_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return ``True`` when native-first routing is enabled (default-ON unless opted out)."""
    if is_native_blood_disabled(env=env):
        return False
    env_map = os.environ if env is None else env
    raw = env_map.get(NATIVE_FIRST_ENV, "")
    return not (isinstance(raw, str) and raw.strip().lower() in DEFAULT_OPT_OUT_FALSY)


def is_native_target_default_on(
    target: str,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return ``True`` when a Pure-Blood S0 cutover target defaults to native-first."""
    if not is_native_first_enabled(env=env):
        return False
    norm = str(target).strip().lower().replace("-", "_")
    if norm == "bus_comms":
        norm = "bus"
    return norm in DEFAULT_ON_CUTOVER_TARGETS


def evaluate_native_dispatch_gate(
    *,
    verified: bool,
    has_binary: bool,
    tampered: bool = False,
    disabled: bool = False,
    verification_reason: str = "",
) -> NativeGateDecision:
    """Evaluate fail-closed eligibility to execute a native Blood binary."""
    if disabled:
        return NativeGateDecision(
            allow_native=False,
            reason="native_disabled",
            tampered=False,
        )
    if tampered:
        return NativeGateDecision(
            allow_native=False,
            reason=verification_reason or "sha256_mismatch",
            tampered=True,
        )
    if not has_binary:
        return NativeGateDecision(
            allow_native=False,
            reason=verification_reason or "binary_missing",
            tampered=False,
        )
    if not verified:
        return NativeGateDecision(
            allow_native=False,
            reason=verification_reason or "binary_unverified",
            tampered=False,
        )
    return NativeGateDecision(
        allow_native=True,
        reason=verification_reason or "verified",
        tampered=False,
    )


def classify_native_process_outcome(
    *,
    returncode: int | None,
    timed_out: bool = False,
    os_error: str | None = None,
    fallback_on_nonzero: bool = True,
) -> NativeProcessOutcome:
    """Classify the outcome of spawning a verified native Blood process."""
    if timed_out:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason="native_timeout",
            record_cb_failure=True,
            trip_breaker=False,
        )
    if os_error is not None:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason=f"native_os_error:{os_error}" if os_error else "native_os_error",
            record_cb_failure=True,
            trip_breaker=False,
        )
    if returncode is None:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason="native_no_exit_code",
            record_cb_failure=True,
            trip_breaker=False,
        )
    if returncode == EXIT_NOT_YET_LINKED:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason="native_not_yet_linked",
            record_cb_failure=False,
            trip_breaker=False,
        )
    if returncode == 0:
        return NativeProcessOutcome(
            used_native=True,
            should_fallback=False,
            reason="ok",
            record_cb_failure=False,
            trip_breaker=False,
        )
    if fallback_on_nonzero:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason=f"native_nonzero_exit:{returncode}",
            record_cb_failure=True,
            trip_breaker=False,
        )
    return NativeProcessOutcome(
        used_native=False,
        should_fallback=False,
        reason=f"native_exit_{returncode}",
        record_cb_failure=True,
        trip_breaker=False,
    )


def classify_native_dispatch_effect(
    *,
    used_native: bool,
    verdict_verified_parity: bool,
    reason: str = "ok",
) -> tuple[str, bool]:
    """Return ``(action, effective)`` honoring parity verification honestly.

    Only returns ``("dispatch_native_verified", True)`` when BOTH
    ``used_native`` is ``True`` AND ``verdict_verified_parity`` is ``True``.
    """
    _ = reason
    if used_native is True:
        if verdict_verified_parity is True:
            return ("dispatch_native_verified", True)
        return ("dispatch_native_unverified", False)
    return ("dispatch_fallback", False)


__all__ = (
    "DEFAULT_ON_CUTOVER_TARGETS",
    "DEFAULT_OPT_OUT_FALSY",
    "DEFAULT_OPT_OUT_TRUTHY",
    "EXIT_NOT_YET_LINKED",
    "NATIVE_BIN_ENV",
    "NATIVE_DISABLE_ENV",
    "NATIVE_FIRST_ENV",
    "NativeGateDecision",
    "NativeProcessOutcome",
    "classify_native_dispatch_effect",
    "classify_native_process_outcome",
    "evaluate_native_dispatch_gate",
    "is_native_blood_disabled",
    "is_native_first_enabled",
    "is_native_target_default_on",
)
