"""Pure-Blood hook/bus fast-path fallback guard with verdict monotonicity.

Pure Python 3.10+ standard library only; zero external dependencies.

Guarantees:
1. Empty ``{}``, blank/whitespace-only, malformed JSON, non-dict JSON, ``None``,
   or exceptions from a native fast-path call NEVER short-circuit to ``ALLOW``;
   they deterministically route to the Python oracle fallback.
2. Verdict monotonicity: if the native fast-path signaled ``BLOCK`` (via verdict
   dict, partial output, or explicit ``native_verdict_hint``), a fallback result
   of ``ALLOW`` raises :class:`VerdictSofteningError`.
3. Emits a JSON-serializable :class:`FallbackReceipt` capturing latency and
   deterministic root-cause reason strings.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

_VERDICT_KEYS: tuple[str, ...] = (
    "verdict",
    "decision",
    "action",
    "permissionDecision",
    "permission_decision",
)
_BLOCK_TOKENS: frozenset[str] = frozenset(
    {"block", "blocked", "deny", "denied", "reject", "rejected", "forbid", "forbidden"}
)
_ALLOW_TOKENS: frozenset[str] = frozenset(
    {"allow", "allowed", "permit", "permitted", "pass", "approve", "approved", "ok"}
)


class VerdictSofteningError(RuntimeError):
    """Raised when a fallback oracle attempts to soften a native BLOCK to ALLOW."""

    def __init__(
        self,
        message: str,
        *,
        native_verdict: str = "BLOCK",
        fallback_verdict: str = "ALLOW",
        reason: str = "verdict_softening_blocked",
        operation: str = "fastpath",
    ) -> None:
        super().__init__(message)
        self.native_verdict = native_verdict
        self.fallback_verdict = fallback_verdict
        self.reason = reason
        self.operation = operation


@dataclass(frozen=True)
class FallbackReceipt:
    """Structured latency and root-cause receipt for a guarded fast-path call."""

    operation: str
    used_fallback: bool
    native_verdict: str | None
    fallback_verdict: str | None
    final_verdict: str
    reason: str
    native_latency_ms: float
    fallback_latency_ms: float
    total_latency_ms: float
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation of this receipt."""
        return {
            "operation": self.operation,
            "used_fallback": self.used_fallback,
            "native_verdict": self.native_verdict,
            "fallback_verdict": self.fallback_verdict,
            "final_verdict": self.final_verdict,
            "reason": self.reason,
            "native_latency_ms": self.native_latency_ms,
            "fallback_latency_ms": self.fallback_latency_ms,
            "total_latency_ms": self.total_latency_ms,
            "metadata": dict(self.metadata),
        }


def _normalize_token(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    norm = value.strip().lower()
    if norm in _BLOCK_TOKENS:
        return "BLOCK"
    if norm in _ALLOW_TOKENS:
        return "ALLOW"
    return None


def classify_verdict(payload: Any) -> str | None:
    """Normalize a native or fallback payload into ``'BLOCK'``, ``'ALLOW'``, or ``None``."""
    if isinstance(payload, str):
        token = _normalize_token(payload)
        if token is not None:
            return token
        stripped = payload.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return None
        if isinstance(parsed, Mapping):
            return classify_verdict(parsed)
        return None

    if not isinstance(payload, Mapping):
        return None

    for key in _VERDICT_KEYS:
        if key in payload:
            token = _normalize_token(payload[key])
            if token is not None:
                return token

    if payload.get("blocked") is True:
        return "BLOCK"
    if payload.get("allow") is False or payload.get("allowed") is False:
        return "BLOCK"
    if payload.get("ok") is False:
        return "BLOCK"

    if payload.get("blocked") is False:
        return "ALLOW"
    if payload.get("allow") is True or payload.get("allowed") is True:
        return "ALLOW"
    if payload.get("ok") is True:
        return "ALLOW"

    return None


def validate_native_output(raw_output: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Validate raw native output, rejecting empty/blank/malformed/non-dict values.

    Returns ``(parsed_dict, None)`` when valid, or ``(None, reason)`` when the
    caller must route to the Python oracle fallback.
    """
    if raw_output is None:
        return (None, "native_returned_none")

    if isinstance(raw_output, dict):
        if not raw_output:
            return (None, "native_empty_dict")
        return (raw_output, None)

    if isinstance(raw_output, str):
        stripped = raw_output.strip()
        if not stripped:
            return (None, "native_blank_stdout")
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return (None, "native_malformed_json")
        if not isinstance(parsed, dict):
            return (None, f"native_non_dict_json:{type(parsed).__name__}")
        if not parsed:
            return (None, "native_empty_dict")
        return (parsed, None)

    return (None, f"native_invalid_type:{type(raw_output).__name__}")


def _extract_native_block_signal(raw_output: Any, hint: str | None) -> str | None:
    hint_verdict = _normalize_token(hint)
    if hint_verdict == "BLOCK":
        return "BLOCK"
    raw_verdict = classify_verdict(raw_output)
    if raw_verdict == "BLOCK":
        return "BLOCK"
    return hint_verdict or raw_verdict


def evaluate_with_fallback_guard(
    native_fn: Callable[[], Any],
    fallback_fn: Callable[[], Any],
    *,
    operation: str = "fastpath",
    native_verdict_hint: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[Any, FallbackReceipt]:
    """Execute ``native_fn`` with strict validation, fallback routing, and monotonicity.

    Returns ``(result, receipt)``. Raises :class:`VerdictSofteningError` if the
    native path signaled ``BLOCK`` and the fallback oracle returns ``ALLOW``.
    """
    meta = dict(metadata) if metadata is not None else {}
    t_total_start = time.perf_counter()

    native_raw: Any = None
    native_dict: dict[str, Any] | None = None
    fallback_reason: str | None = None

    t_native_start = time.perf_counter()
    try:
        native_raw = native_fn()
    except Exception as exc:  # noqa: BLE001 - guard routes any native failure to fallback
        fallback_reason = f"native_exception:{type(exc).__name__}"
    native_latency_ms = round(max(0.0, (time.perf_counter() - t_native_start) * 1000.0), 3)

    if fallback_reason is None:
        native_dict, fallback_reason = validate_native_output(native_raw)

    if fallback_reason is None and native_dict is not None:
        native_verdict = classify_verdict(native_dict) or _normalize_token(native_verdict_hint) or "UNKNOWN"
        total_latency_ms = round(max(0.0, (time.perf_counter() - t_total_start) * 1000.0), 3)
        receipt = FallbackReceipt(
            operation=operation,
            used_fallback=False,
            native_verdict=native_verdict,
            fallback_verdict=None,
            final_verdict=native_verdict,
            reason="ok",
            native_latency_ms=native_latency_ms,
            fallback_latency_ms=0.0,
            total_latency_ms=total_latency_ms,
            metadata=meta,
        )
        return (native_dict, receipt)

    native_signal = _extract_native_block_signal(native_raw, native_verdict_hint)

    t_fallback_start = time.perf_counter()
    fallback_result = fallback_fn()
    fallback_latency_ms = round(max(0.0, (time.perf_counter() - t_fallback_start) * 1000.0), 3)

    fallback_verdict = classify_verdict(fallback_result) or "UNKNOWN"

    if native_signal == "BLOCK" and fallback_verdict == "ALLOW":
        raise VerdictSofteningError(
            f"Refused to soften native BLOCK to fallback ALLOW for operation '{operation}' "
            f"(reason={fallback_reason})",
            native_verdict="BLOCK",
            fallback_verdict="ALLOW",
            reason=fallback_reason or "verdict_softening_blocked",
            operation=operation,
        )

    total_latency_ms = round(max(0.0, (time.perf_counter() - t_total_start) * 1000.0), 3)
    receipt = FallbackReceipt(
        operation=operation,
        used_fallback=True,
        native_verdict=native_signal,
        fallback_verdict=fallback_verdict,
        final_verdict=fallback_verdict,
        reason=fallback_reason or "native_fallback",
        native_latency_ms=native_latency_ms,
        fallback_latency_ms=fallback_latency_ms,
        total_latency_ms=total_latency_ms,
        metadata=meta,
    )
    return (fallback_result, receipt)


__all__ = (
    "FallbackReceipt",
    "VerdictSofteningError",
    "classify_verdict",
    "evaluate_with_fallback_guard",
    "validate_native_output",
)
