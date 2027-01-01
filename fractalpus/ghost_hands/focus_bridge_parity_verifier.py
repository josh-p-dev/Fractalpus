"""Read-only parity and focus-theft fail-closed verifier for ``native_focus_guard_bridge``.

Compares native ``focus_guard_s0`` bridge verdicts against the deterministic pure-stdlib
reference (``evaluate_focus_guard_stdlib``) and optional expected focus/window/desktop
state. Fails closed (``status="fail_closed"``, ``allow=False``) on:

- Malformed or empty inputs (``MALFORMED_INPUT`` / ``EMPTY_INPUT``).
- Focus-theft verdicts (``block_focus_steal``, ``TARGET_IS_FOREGROUND_HWND``,
  ``FOCUS_ON_HUMAN_DESKTOP``) or observed-vs-expected target/focus/desktop mismatch.
- Native vs. stdlib parity divergence (``PARITY_MISMATCH``).
- Unavailable, failing, or malformed native bridge when ``require_native=True``
  (``NATIVE_BRIDGE_UNAVAILABLE``).

Pure Python 3.10+ stdlib only; read-only perception with zero mutation paths.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.native_focus_guard_bridge import (
    evaluate_focus_guard,
    evaluate_focus_guard_stdlib,
    find_focus_guard_binary,
)

FOCUS_THEFT_DECISIONS = frozenset({"block_focus_steal"})
FOCUS_THEFT_REASON_CODES = frozenset(
    {"TARGET_IS_FOREGROUND_HWND", "FOCUS_ON_HUMAN_DESKTOP"}
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class FocusBridgeParityVerdict:
    """Structured result for a single read-only focus-guard bridge parity check."""

    status: str
    allow: bool
    parity_ok: bool
    focus_theft_detected: bool
    reasons: tuple[str, ...]
    backend: str
    native_verdict: dict[str, Any] | None
    stdlib_verdict: dict[str, Any]
    checked_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "allow": self.allow,
            "parity_ok": self.parity_ok,
            "focus_theft_detected": self.focus_theft_detected,
            "reasons": list(self.reasons),
            "backend": self.backend,
            "native_verdict": self.native_verdict,
            "stdlib_verdict": self.stdlib_verdict,
            "checked_at": self.checked_at,
        }


@dataclass(frozen=True)
class FocusBridgeParityReport:
    """Aggregated summary for a batch of focus-guard bridge parity checks."""

    status: str
    allow: bool
    total_checked: int
    passed_count: int
    fail_closed_count: int
    parity_mismatch_count: int
    focus_theft_count: int
    verdicts: tuple[FocusBridgeParityVerdict, ...]
    checked_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "allow": self.allow,
            "total_checked": self.total_checked,
            "passed_count": self.passed_count,
            "fail_closed_count": self.fail_closed_count,
            "parity_mismatch_count": self.parity_mismatch_count,
            "focus_theft_count": self.focus_theft_count,
            "verdicts": [v.to_dict() for v in self.verdicts],
            "checked_at": self.checked_at,
        }


def _parse_input_mapping(
    raw_input: Mapping[str, Any] | str | bytes,
) -> tuple[dict[str, Any] | None, str | None]:
    """Decode and validate raw input into a dict, or return ``(None, reason_code)``."""
    if isinstance(raw_input, Mapping):
        return dict(raw_input), None
    if isinstance(raw_input, (str, bytes)):
        text = (
            raw_input.decode("utf-8", errors="replace")
            if isinstance(raw_input, bytes)
            else raw_input
        )
        if not text.strip():
            return None, "EMPTY_INPUT"
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            return None, "MALFORMED_INPUT"
        if not isinstance(decoded, dict):
            return None, "MALFORMED_INPUT"
        return decoded, None
    return None, "MALFORMED_INPUT"


def _is_focus_theft_verdict(verdict: Mapping[str, Any] | None) -> bool:
    if not isinstance(verdict, Mapping):
        return False
    decision = str(verdict.get("decision", ""))
    if decision in FOCUS_THEFT_DECISIONS:
        return True
    reason_code = str(verdict.get("reason_code", ""))
    if reason_code in FOCUS_THEFT_REASON_CODES:
        return True
    reason_codes = verdict.get("reason_codes")
    if isinstance(reason_codes, (list, tuple, set, frozenset)):
        return any(str(code) in FOCUS_THEFT_REASON_CODES for code in reason_codes)
    return False


def _verdicts_match(
    native_verdict: Mapping[str, Any], stdlib_verdict: Mapping[str, Any]
) -> bool:
    return (
        bool(native_verdict.get("ok")) == bool(stdlib_verdict.get("ok"))
        and bool(native_verdict.get("allow")) == bool(stdlib_verdict.get("allow"))
        and str(native_verdict.get("decision", ""))
        == str(stdlib_verdict.get("decision", ""))
        and str(native_verdict.get("reason_code", ""))
        == str(stdlib_verdict.get("reason_code", ""))
    )


def _check_expected_state(
    payload: Mapping[str, Any],
    *,
    expected_focus_hwnd: int | None,
    expected_target_hwnd: int | None,
    expected_desktop_id: str | None,
) -> list[str]:
    reasons: list[str] = []
    if expected_focus_hwnd is not None:
        observed_fg = payload.get("foreground_hwnd")
        if observed_fg != expected_focus_hwnd:
            reasons.append("EXPECTED_FOREGROUND_HWND_MISMATCH")
    if expected_target_hwnd is not None:
        observed_target = payload.get("target_hwnd")
        if observed_target != expected_target_hwnd:
            reasons.append("EXPECTED_TARGET_HWND_MISMATCH")
    if expected_desktop_id is not None:
        observed_desktop = payload.get("desktop_id")
        if str(observed_desktop) != str(expected_desktop_id):
            reasons.append("EXPECTED_DESKTOP_ID_MISMATCH")
    return reasons


def verify_focus_bridge_parity(
    raw_input: Mapping[str, Any] | str | bytes,
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
    require_native: bool = False,
    expected_focus_hwnd: int | None = None,
    expected_target_hwnd: int | None = None,
    expected_desktop_id: str | None = None,
    native_evaluator: Callable[..., dict[str, Any]] | None = None,
    stdlib_evaluator: Callable[[Any], dict[str, Any]] | None = None,
) -> FocusBridgeParityVerdict:
    """Verify focus-guard bridge parity and fail closed on focus-theft or divergence."""
    checked_at = _utc_now_iso()
    eval_stdlib = stdlib_evaluator or evaluate_focus_guard_stdlib
    payload, parse_error = _parse_input_mapping(raw_input)

    if parse_error is not None:
        stdlib_verdict = eval_stdlib(raw_input)
        return FocusBridgeParityVerdict(
            status="fail_closed",
            allow=False,
            parity_ok=False,
            focus_theft_detected=False,
            reasons=(parse_error,),
            backend="stdlib_fallback",
            native_verdict=None,
            stdlib_verdict=stdlib_verdict,
            checked_at=checked_at,
        )

    assert payload is not None
    stdlib_verdict = eval_stdlib(payload)
    reasons: list[str] = []
    parity_ok = True
    focus_theft_detected = _is_focus_theft_verdict(stdlib_verdict)
    native_verdict: dict[str, Any] | None = None
    backend = str(stdlib_verdict.get("backend", "stdlib_fallback"))

    # Evaluate native bridge (or injected native evaluator for deterministic parity testing).
    if native_evaluator is not None:
        try:
            candidate = native_evaluator(
                payload, binary_path=binary_path, timeout_s=timeout_s
            )
        except Exception:  # noqa: BLE001 — fail closed on any native bridge error
            candidate = None
        if isinstance(candidate, dict) and "decision" in candidate:
            native_verdict = candidate
            backend = str(candidate.get("backend", "native_blood_s0"))
        else:
            parity_ok = False
            reasons.append("NATIVE_BRIDGE_UNAVAILABLE")
    else:
        bin_path = find_focus_guard_binary(binary_path)
        if bin_path is None:
            if require_native:
                parity_ok = False
                reasons.append("NATIVE_BRIDGE_UNAVAILABLE")
        else:
            try:
                candidate = evaluate_focus_guard(
                    payload, binary_path=bin_path, timeout_s=timeout_s
                )
            except Exception:  # noqa: BLE001 — fail closed on any native bridge error
                candidate = None
            if (
                isinstance(candidate, dict)
                and "decision" in candidate
                and (
                    not require_native
                    or candidate.get("backend") != "stdlib_fallback"
                )
            ):
                native_verdict = candidate
                backend = str(candidate.get("backend", "native_blood_s0"))
            elif require_native:
                parity_ok = False
                reasons.append("NATIVE_BRIDGE_UNAVAILABLE")

    if native_verdict is not None:
        if _is_focus_theft_verdict(native_verdict):
            focus_theft_detected = True
        if not _verdicts_match(native_verdict, stdlib_verdict):
            parity_ok = False
            reasons.append("PARITY_MISMATCH")

    # Check expected-vs-observed focus/window/desktop state.
    expected_mismatches = _check_expected_state(
        payload,
        expected_focus_hwnd=expected_focus_hwnd,
        expected_target_hwnd=expected_target_hwnd,
        expected_desktop_id=expected_desktop_id,
    )
    if expected_mismatches:
        focus_theft_detected = True
        reasons.extend(expected_mismatches)

    # Propagate focus-theft and block reasons.
    if focus_theft_detected:
        for source in (stdlib_verdict, native_verdict):
            if not isinstance(source, Mapping):
                continue
            code = str(source.get("reason_code", ""))
            if code in FOCUS_THEFT_REASON_CODES and code not in reasons:
                reasons.append(code)
            if (
                str(source.get("decision", "")) in FOCUS_THEFT_DECISIONS
                and "block_focus_steal" not in reasons
            ):
                reasons.append("block_focus_steal")

    stdlib_allow = bool(stdlib_verdict.get("allow", False))
    native_allow = (
        bool(native_verdict.get("allow", False))
        if native_verdict is not None
        else stdlib_allow
    )
    if not stdlib_allow or not native_allow:
        for source in (stdlib_verdict, native_verdict):
            if not isinstance(source, Mapping):
                continue
            code = str(source.get("reason_code", ""))
            if code and code != "CLEAR" and code not in reasons:
                reasons.append(code)

    fail_closed = (
        not parity_ok
        or focus_theft_detected
        or not stdlib_allow
        or not native_allow
        or bool(reasons)
    )
    if not fail_closed:
        return FocusBridgeParityVerdict(
            status="ok",
            allow=True,
            parity_ok=True,
            focus_theft_detected=False,
            reasons=("CLEAR",),
            backend=backend,
            native_verdict=native_verdict,
            stdlib_verdict=stdlib_verdict,
            checked_at=checked_at,
        )

    return FocusBridgeParityVerdict(
        status="fail_closed",
        allow=False,
        parity_ok=parity_ok,
        focus_theft_detected=focus_theft_detected,
        reasons=tuple(reasons) if reasons else ("FAIL_CLOSED",),
        backend=backend,
        native_verdict=native_verdict,
        stdlib_verdict=stdlib_verdict,
        checked_at=checked_at,
    )


def verify_focus_bridge_parity_batch(
    cases: Iterable[Mapping[str, Any] | str | bytes],
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
    require_native: bool = False,
    native_evaluator: Callable[..., dict[str, Any]] | None = None,
    stdlib_evaluator: Callable[[Any], dict[str, Any]] | None = None,
) -> FocusBridgeParityReport:
    """Run ``verify_focus_bridge_parity`` across a batch of payloads and summarize."""
    checked_at = _utc_now_iso()
    verdicts = tuple(
        verify_focus_bridge_parity(
            case,
            binary_path=binary_path,
            timeout_s=timeout_s,
            require_native=require_native,
            native_evaluator=native_evaluator,
            stdlib_evaluator=stdlib_evaluator,
        )
        for case in cases
    )
    total = len(verdicts)
    passed = sum(1 for v in verdicts if v.status == "ok" and v.allow)
    fail_closed = total - passed
    parity_mismatches = sum(1 for v in verdicts if not v.parity_ok)
    focus_thefts = sum(1 for v in verdicts if v.focus_theft_detected)
    overall_ok = total > 0 and fail_closed == 0
    return FocusBridgeParityReport(
        status="ok" if overall_ok else "fail_closed",
        allow=overall_ok,
        total_checked=total,
        passed_count=passed,
        fail_closed_count=fail_closed,
        parity_mismatch_count=parity_mismatches,
        focus_theft_count=focus_thefts,
        verdicts=verdicts,
        checked_at=checked_at,
    )
