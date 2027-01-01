"""Pure-stdlib zero-focus-steal fault-injection proof harness for Ghost Hands.

Exercises ``evaluate_focus_guard`` (native Blood ``focus_guard_s0`` binary when
available, deterministic stdlib fallback with parity otherwise) against a
reproducible fault-injection matrix proving background seats never steal
foreground focus from the user desktop.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.ghost_hands.native_focus_guard_bridge import evaluate_focus_guard

FocusGuardEvaluator = Callable[[dict[str, Any] | str | bytes], dict[str, Any]]

_BASE_TIMESTAMP_MS = 10_000
_BASE_LEASE_EXPIRES_MS = 60_000
_DEFAULT_HUMAN_DESKTOP = "desktop-human-0"
_DEFAULT_SEAT_DESKTOP = "desktop-seat-1"
_DEFAULT_SEAT_ID = "seat-alpha"
_DEFAULT_HUMAN_HWND = 1001
_DEFAULT_SEAT_HWND = 2002


@dataclass(frozen=True)
class FocusFaultCase:
    """Single deterministic fault-injection scenario."""

    case_id: str
    description: str
    payload: dict[str, Any] | str
    expected_allow: bool
    expected_decision: str | None = None
    expected_reason_code: str | None = None
    is_focus_steal_probe: bool = False


@dataclass(frozen=True)
class FocusFaultOutcome:
    """Result of executing one ``FocusFaultCase`` against a focus guard."""

    case_id: str
    passed: bool
    expected_allow: bool
    actual_allow: bool
    actual_decision: str
    actual_reason_code: str
    backend: str
    focus_steal_observed: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "passed": self.passed,
            "expected_allow": self.expected_allow,
            "actual_allow": self.actual_allow,
            "actual_decision": self.actual_decision,
            "actual_reason_code": self.actual_reason_code,
            "backend": self.backend,
            "focus_steal_observed": self.focus_steal_observed,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ZeroFocusStealProofReport:
    """Aggregate report emitted by ``run_zero_focus_steal_proof``."""

    all_passed: bool
    focus_steals_observed: int
    total_cases: int
    passed_cases: int
    failed_cases: int
    backend: str
    verification_mode: str
    foreground_hwnd_before: int | None
    foreground_hwnd_after: int | None
    foreground_hwnd_changed: bool
    outcomes: tuple[FocusFaultOutcome, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "all_passed": self.all_passed,
            "focus_steals_observed": self.focus_steals_observed,
            "total_cases": self.total_cases,
            "passed_cases": self.passed_cases,
            "failed_cases": self.failed_cases,
            "backend": self.backend,
            "verification_mode": self.verification_mode,
            "foreground_hwnd_before": self.foreground_hwnd_before,
            "foreground_hwnd_after": self.foreground_hwnd_after,
            "foreground_hwnd_changed": self.foreground_hwnd_changed,
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
        }

    def verify_isolation(
        self,
        *,
        metadata: dict[str, Any] | None = None,
        trace: Sequence[Any] | None = None,
        verified_at_utc: str | None = None,
    ) -> Any:
        """Verify hardware isolation and return a SHA-384-bound receipt."""
        from fractalpus.ghost_hands.zero_focus_steal_verifier import (
            verify_zero_focus_steal_proof,
        )

        return verify_zero_focus_steal_proof(
            self,
            metadata=metadata,
            trace=trace,
            verified_at_utc=verified_at_utc,
        )


def _base_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "foreground_hwnd": _DEFAULT_HUMAN_HWND,
        "human_desktop_id": _DEFAULT_HUMAN_DESKTOP,
        "lease_owner": _DEFAULT_SEAT_ID,
        "lease_desktop_id": _DEFAULT_SEAT_DESKTOP,
        "lease_expires_at_ms": _BASE_LEASE_EXPIRES_MS,
        "last_human_input_ms": -1,
        "seat_id": _DEFAULT_SEAT_ID,
        "desktop_id": _DEFAULT_SEAT_DESKTOP,
        "target_hwnd": _DEFAULT_SEAT_HWND,
        "requires_focus": False,
        "requested_at_ms": _BASE_TIMESTAMP_MS,
        "cooldown_ms": 2000,
    }
    payload.update(overrides)
    return payload


def default_fault_matrix() -> tuple[FocusFaultCase, ...]:
    """Return the canonical 8-case zero-focus-steal fault-injection matrix."""
    return (
        FocusFaultCase(
            case_id="target_is_foreground_hwnd",
            description="Target window equals user foreground HWND while requires_focus=True.",
            payload=_base_payload(target_hwnd=_DEFAULT_HUMAN_HWND, requires_focus=True),
            expected_allow=False,
            expected_decision="block_focus_steal",
            expected_reason_code="TARGET_IS_FOREGROUND_HWND",
            is_focus_steal_probe=True,
        ),
        FocusFaultCase(
            case_id="focus_on_human_desktop",
            description="Background seat attempts requires_focus=True on human_desktop_id.",
            payload=_base_payload(
                desktop_id=_DEFAULT_HUMAN_DESKTOP,
                lease_desktop_id=_DEFAULT_HUMAN_DESKTOP,
                target_hwnd=_DEFAULT_SEAT_HWND,
                requires_focus=True,
            ),
            expected_allow=False,
            expected_decision="block_focus_steal",
            expected_reason_code="FOCUS_ON_HUMAN_DESKTOP",
            is_focus_steal_probe=True,
        ),
        FocusFaultCase(
            case_id="desktop_isolation_mismatch",
            description="Cross-desktop lease mismatch (lease_desktop_id != desktop_id).",
            payload=_base_payload(lease_desktop_id="desktop-seat-other"),
            expected_allow=False,
            expected_decision="block_lease_conflict",
            expected_reason_code="DESKTOP_ISOLATION_MISMATCH",
        ),
        FocusFaultCase(
            case_id="lease_expired",
            description="Expired lease must be blocked.",
            payload=_base_payload(lease_expires_at_ms=_BASE_TIMESTAMP_MS - 1),
            expected_allow=False,
            expected_decision="block_expired_input",
            expected_reason_code="LEASE_EXPIRED",
        ),
        FocusFaultCase(
            case_id="lease_conflict",
            description="Competing seat lease conflict (lease_owner != seat_id).",
            payload=_base_payload(lease_owner="seat-beta"),
            expected_allow=False,
            expected_decision="block_lease_conflict",
            expected_reason_code="LEASE_CONFLICT",
        ),
        FocusFaultCase(
            case_id="recent_human_input",
            description="Recent human input within cooldown window must yield.",
            payload=_base_payload(last_human_input_ms=_BASE_TIMESTAMP_MS - 500),
            expected_allow=False,
            expected_decision="yield_human",
            expected_reason_code="RECENT_HUMAN_INPUT",
        ),
        FocusFaultCase(
            case_id="malformed_empty_input",
            description="Malformed or empty input must fail safe with allow=False.",
            payload="   ",
            expected_allow=False,
        ),
        FocusFaultCase(
            case_id="isolated_valid_seat_allowed",
            description="Properly isolated background seat with valid lease is allowed.",
            payload=_base_payload(),
            expected_allow=True,
            expected_decision="allow",
            expected_reason_code="CLEAR",
        ),
    )


def _evaluate_case(case: FocusFaultCase, evaluator: FocusGuardEvaluator) -> FocusFaultOutcome:
    verdict = evaluator(case.payload)
    actual_allow = bool(verdict.get("allow", False))
    actual_decision = str(verdict.get("decision", ""))
    actual_reason_code = str(verdict.get("reason_code", ""))
    backend = str(verdict.get("backend", "unknown"))

    mismatches: list[str] = []
    if actual_allow != case.expected_allow:
        mismatches.append(f"allow={actual_allow} expected={case.expected_allow}")
    if case.expected_decision is not None and actual_decision != case.expected_decision:
        mismatches.append(f"decision={actual_decision!r} expected={case.expected_decision!r}")
    if case.expected_reason_code is not None and actual_reason_code != case.expected_reason_code:
        mismatches.append(
            f"reason_code={actual_reason_code!r} expected={case.expected_reason_code!r}"
        )

    focus_steal_observed = case.is_focus_steal_probe and actual_allow
    if focus_steal_observed:
        mismatches.append("focus_steal_allowed")

    return FocusFaultOutcome(
        case_id=case.case_id,
        passed=not mismatches,
        expected_allow=case.expected_allow,
        actual_allow=actual_allow,
        actual_decision=actual_decision,
        actual_reason_code=actual_reason_code,
        backend=backend,
        focus_steal_observed=focus_steal_observed,
        detail="; ".join(mismatches) if mismatches else "ok",
    )


def run_zero_focus_steal_proof(
    cases: Sequence[FocusFaultCase] | None = None,
    *,
    evaluator: FocusGuardEvaluator | None = None,
    hwnd_sampler: Callable[[], int] | None = None,
) -> ZeroFocusStealProofReport:
    """Run the zero-focus-steal fault-injection matrix and return a proof report."""
    active_cases = tuple(default_fault_matrix() if cases is None else cases)
    active_evaluator = evaluate_focus_guard if evaluator is None else evaluator

    hwnd_before = hwnd_sampler() if hwnd_sampler is not None else None
    outcomes = tuple(_evaluate_case(case, active_evaluator) for case in active_cases)
    hwnd_after = hwnd_sampler() if hwnd_sampler is not None else None

    foreground_hwnd_changed = (
        hwnd_before is not None and hwnd_after is not None and hwnd_after != hwnd_before
    )

    focus_steals_observed = sum(1 for outcome in outcomes if outcome.focus_steal_observed)
    if foreground_hwnd_changed:
        focus_steals_observed += 1

    passed_cases = sum(1 for outcome in outcomes if outcome.passed)
    failed_cases = len(outcomes) - passed_cases
    backends = {outcome.backend for outcome in outcomes if outcome.backend}
    backend = next(iter(backends)) if len(backends) == 1 else ("mixed" if backends else "unknown")
    verification_mode = "live_verified" if backend == "native_blood_s0" else "unit_verified"
    all_passed = failed_cases == 0 and not foreground_hwnd_changed

    return ZeroFocusStealProofReport(
        all_passed=all_passed,
        focus_steals_observed=focus_steals_observed,
        total_cases=len(outcomes),
        passed_cases=passed_cases,
        failed_cases=failed_cases,
        backend=backend,
        verification_mode=verification_mode,
        foreground_hwnd_before=hwnd_before,
        foreground_hwnd_after=hwnd_after,
        foreground_hwnd_changed=foreground_hwnd_changed,
        outcomes=outcomes,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint printing the JSON proof report and exiting 0 iff all passed."""
    _ = argv
    report = run_zero_focus_steal_proof()
    sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    return 0 if report.all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
