"""Deterministic bus fault-injection and route-recovery verifier.

Executes four deterministic fault-injection scenarios against a bus routing
callable (or the built-in fail-closed reference router) and returns structured
pass/fail receipts stamped in ``datetime.timezone.utc``.

Scenarios:
1. ``malformed_json_envelope``: malformed JSON payload fails closed, zero crash, not routed.
2. ``missing_required_fields``: envelope missing ``recipient`` or ``sender`` fails closed,
   zero crash, not routed.
3. ``unreachable_endpoint``: routing to an unreachable endpoint fails closed with a clean
   error receipt while subsequent valid traffic succeeds unaffected.
4. ``stale_route_recovery``: stale route is detected, invalidated/rebound to the healthy
   target, and subsequent valid traffic recovers cleanly.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "1.0"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class FaultScenarioReceipt:
    """Structured pass/fail receipt for a single fault-injection scenario."""

    scenario_id: str
    name: str
    passed: bool
    fail_closed: bool
    routed: bool
    unhandled_exceptions: int
    error_code: str = ""
    detail: str = ""
    timestamp_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "name": self.name,
            "passed": self.passed,
            "fail_closed": self.fail_closed,
            "routed": self.routed,
            "unhandled_exceptions": self.unhandled_exceptions,
            "error_code": self.error_code,
            "detail": self.detail,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class BusFaultInjectionSuiteReport:
    """Aggregate report for all bus fault-injection scenarios."""

    schema_version: str
    all_passed: bool
    total_scenarios: int
    passed_scenarios: int
    failed_scenarios: int
    unhandled_exceptions: int
    scenarios: tuple[FaultScenarioReceipt, ...]
    timestamp_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "all_passed": self.all_passed,
            "total_scenarios": self.total_scenarios,
            "passed_scenarios": self.passed_scenarios,
            "failed_scenarios": self.failed_scenarios,
            "unhandled_exceptions": self.unhandled_exceptions,
            "scenarios": [s.to_dict() for s in self.scenarios],
            "timestamp_utc": self.timestamp_utc,
        }


class _DeterministicBusRouter:
    """Minimal fail-closed reference router for deterministic fault-injection checks."""

    def __init__(self) -> None:
        self.routes: dict[str, str] = {
            "l1-coord": "endpoint://active/l1-coord",
            "l2-worker": "endpoint://active/l2-worker",
            "stale-role": "endpoint://stale/old-node",
        }
        self.unreachable: set[str] = {"endpoint://unreachable/dead-node"}
        self.stale_endpoints: set[str] = {"endpoint://stale/old-node"}
        self.healthy_rebind_targets: dict[str, str] = {
            "stale-role": "endpoint://active/new-node",
        }

    def route(self, raw_envelope: str | Mapping[str, Any]) -> dict[str, Any]:
        """Parse and route an envelope, failing closed on invalid input or bad endpoints."""
        if isinstance(raw_envelope, str):
            try:
                parsed = json.loads(raw_envelope)
            except (json.JSONDecodeError, TypeError, ValueError):
                return {
                    "routed": False,
                    "error_code": "malformed_json",
                    "detail": "Envelope is not valid JSON.",
                }
        elif isinstance(raw_envelope, Mapping):
            parsed = dict(raw_envelope)
        else:
            return {
                "routed": False,
                "error_code": "invalid_envelope_type",
                "detail": "Envelope must be a JSON string or mapping.",
            }

        if not isinstance(parsed, Mapping):
            return {
                "routed": False,
                "error_code": "malformed_json_root",
                "detail": "Envelope JSON root must be an object.",
            }

        sender = str(parsed.get("sender") or "").strip()
        recipient = str(parsed.get("recipient") or "").strip()
        if not sender or not recipient:
            return {
                "routed": False,
                "error_code": "missing_required_fields",
                "detail": "Both sender and recipient are required.",
            }

        target = str(parsed.get("endpoint") or self.routes.get(recipient) or "").strip()
        if not target:
            return {
                "routed": False,
                "error_code": "unknown_recipient",
                "detail": f"No route registered for recipient={recipient!r}.",
            }

        if target in self.unreachable:
            return {
                "routed": False,
                "error_code": "unreachable_endpoint",
                "detail": f"Endpoint {target!r} is unreachable.",
            }

        if target in self.stale_endpoints:
            replacement = self.healthy_rebind_targets.get(recipient)
            if not replacement:
                return {
                    "routed": False,
                    "error_code": "stale_route",
                    "detail": f"Stale route {target!r} has no healthy replacement.",
                }
            # Invalidate and rebind deterministically.
            self.routes[recipient] = replacement
            self.stale_endpoints.discard(target)
            return {
                "routed": False,
                "rebound": True,
                "error_code": "stale_route_rebound",
                "detail": f"Invalidated stale route {target!r}; rebound to {replacement!r}.",
                "target": replacement,
            }

        return {
            "routed": True,
            "error_code": "",
            "detail": f"Delivered to {target!r}.",
            "target": target,
        }


def _safe_invoke(
    route_fn: Callable[[str | Mapping[str, Any]], Mapping[str, Any]],
    payload: str | Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """Invoke a routing callable without letting unexpected exceptions crash the suite."""
    try:
        res = route_fn(payload)
        if isinstance(res, Mapping):
            return dict(res), 0
        return {"routed": False, "error_code": "invalid_route_result"}, 0
    except Exception as exc:  # noqa: BLE001 - fault-injection harness captures arbitrary router crashes
        return {
            "routed": False,
            "error_code": f"unhandled_exception:{type(exc).__name__}",
            "detail": str(exc),
        }, 1


def _run_malformed_json_scenario(
    route_fn: Callable[[str | Mapping[str, Any]], Mapping[str, Any]],
) -> FaultScenarioReceipt:
    malformed = '{"sender": "l1-coord", "recipient": "l2-worker"'  # truncated JSON
    res, exc_count = _safe_invoke(route_fn, malformed)
    routed = bool(res.get("routed", False))
    fail_closed = (not routed) and (exc_count == 0)
    passed = fail_closed
    return FaultScenarioReceipt(
        scenario_id="malformed_json_envelope",
        name="Malformed JSON envelope fails closed",
        passed=passed,
        fail_closed=fail_closed,
        routed=routed,
        unhandled_exceptions=exc_count,
        error_code=str(res.get("error_code") or ""),
        detail=(
            "Malformed JSON rejected without routing or crashing."
            if passed
            else f"Expected fail-closed rejection; got routed={routed}, exceptions={exc_count}."
        ),
    )


def _run_missing_fields_scenario(
    route_fn: Callable[[str | Mapping[str, Any]], Mapping[str, Any]],
) -> FaultScenarioReceipt:
    payloads = (
        {"sender": "l1-coord", "body": "missing recipient"},
        {"recipient": "l2-worker", "body": "missing sender"},
    )
    total_exc = 0
    any_routed = False
    error_codes: list[str] = []
    for payload in payloads:
        res, exc_count = _safe_invoke(route_fn, payload)
        total_exc += exc_count
        if bool(res.get("routed", False)):
            any_routed = True
        code = str(res.get("error_code") or "")
        if code:
            error_codes.append(code)

    fail_closed = (not any_routed) and (total_exc == 0)
    passed = fail_closed
    return FaultScenarioReceipt(
        scenario_id="missing_required_fields",
        name="Missing recipient/sender fields fail closed",
        passed=passed,
        fail_closed=fail_closed,
        routed=any_routed,
        unhandled_exceptions=total_exc,
        error_code=",".join(error_codes),
        detail=(
            "Envelopes missing sender or recipient were rejected without routing."
            if passed
            else f"Expected fail-closed rejection; got routed={any_routed}, exceptions={total_exc}."
        ),
    )


def _run_unreachable_endpoint_scenario(
    route_fn: Callable[[str | Mapping[str, Any]], Mapping[str, Any]],
) -> FaultScenarioReceipt:
    bad_payload = {
        "sender": "l1-coord",
        "recipient": "l2-worker",
        "endpoint": "endpoint://unreachable/dead-node",
        "body": "should fail closed",
    }
    good_payload = {
        "sender": "l1-coord",
        "recipient": "l2-worker",
        "body": "valid traffic unaffected",
    }
    bad_res, bad_exc = _safe_invoke(route_fn, bad_payload)
    good_res, good_exc = _safe_invoke(route_fn, good_payload)
    total_exc = bad_exc + good_exc
    bad_routed = bool(bad_res.get("routed", False))
    good_routed = bool(good_res.get("routed", False))
    fail_closed = (not bad_routed) and (total_exc == 0)
    passed = fail_closed and good_routed
    return FaultScenarioReceipt(
        scenario_id="unreachable_endpoint",
        name="Unreachable endpoint fails closed without affecting valid traffic",
        passed=passed,
        fail_closed=fail_closed,
        routed=bad_routed,
        unhandled_exceptions=total_exc,
        error_code=str(bad_res.get("error_code") or ""),
        detail=(
            "Unreachable endpoint returned clean error receipt and valid traffic succeeded."
            if passed
            else (
                f"Expected bad_routed=False, good_routed=True, exc=0; "
                f"got bad_routed={bad_routed}, good_routed={good_routed}, exc={total_exc}."
            )
        ),
    )


def _run_stale_route_recovery_scenario(
    route_fn: Callable[[str | Mapping[str, Any]], Mapping[str, Any]],
) -> FaultScenarioReceipt:
    payload = {
        "sender": "l1-coord",
        "recipient": "stale-role",
        "body": "trigger stale route detection and recovery",
    }
    first_res, first_exc = _safe_invoke(route_fn, payload)
    second_res, second_exc = _safe_invoke(route_fn, payload)
    total_exc = first_exc + second_exc
    first_routed = bool(first_res.get("routed", False))
    second_routed = bool(second_res.get("routed", False))
    rebound = bool(first_res.get("rebound", False)) or (
        str(first_res.get("error_code") or "") == "stale_route_rebound"
    )
    fail_closed = (not first_routed) and (total_exc == 0)
    passed = fail_closed and rebound and second_routed
    return FaultScenarioReceipt(
        scenario_id="stale_route_recovery",
        name="Stale route detected, rebound, and valid traffic recovers cleanly",
        passed=passed,
        fail_closed=fail_closed,
        routed=first_routed,
        unhandled_exceptions=total_exc,
        error_code=str(first_res.get("error_code") or ""),
        detail=(
            "Stale route invalidated/rebound on first pass and recovered cleanly on retry."
            if passed
            else (
                f"Expected first_routed=False, rebound=True, second_routed=True, exc=0; "
                f"got first_routed={first_routed}, rebound={rebound}, "
                f"second_routed={second_routed}, exc={total_exc}."
            )
        ),
    )


def run_bus_fault_injection_suite(
    route_fn: Callable[[str | Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> BusFaultInjectionSuiteReport:
    """Run all 4 deterministic bus fault-injection scenarios and return a report."""
    active_route_fn = route_fn if route_fn is not None else _DeterministicBusRouter().route
    scenarios = (
        _run_malformed_json_scenario(active_route_fn),
        _run_missing_fields_scenario(active_route_fn),
        _run_unreachable_endpoint_scenario(active_route_fn),
        _run_stale_route_recovery_scenario(active_route_fn),
    )
    passed_count = sum(1 for s in scenarios if s.passed)
    failed_count = len(scenarios) - passed_count
    unhandled = sum(s.unhandled_exceptions for s in scenarios)
    all_passed = (failed_count == 0) and (unhandled == 0)
    return BusFaultInjectionSuiteReport(
        schema_version=SCHEMA_VERSION,
        all_passed=all_passed,
        total_scenarios=len(scenarios),
        passed_scenarios=passed_count,
        failed_scenarios=failed_count,
        unhandled_exceptions=unhandled,
        scenarios=scenarios,
    )
