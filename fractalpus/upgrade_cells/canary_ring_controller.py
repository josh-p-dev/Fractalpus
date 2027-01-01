"""Staged canary ring rollout and cohort pause controller (ER-1 #8828).

Implements proportional ring progression (``canary -> early -> general``) with
zero invented host-count ceilings (no ``INVENTED_CAP``). Cohort sizes scale
strictly with ``math.ceil(fleet_size * ratio)``. Any ring whose failure rate
reaches or exceeds ``pause_failure_threshold`` (default ``0.10``) immediately
transitions to ``state="PAUSED"`` with a structured ``PauseFailureReceipt`` and
blocks all downstream cohorts.

Pure Python 3.10+ stdlib runtime with atomic JSON persistence via
``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.upgrade_cells.ring_convergence_reporter import (
    RingConvergenceReport,
    RingNodeStatus,
    build_ring_convergence_report,
    nodes_from_rollout_receipts,
)

SCHEMA_VERSION: str = "1.0"
RING_ORDER: tuple[str, ...] = ("canary", "early", "general")
DEFAULT_COHORT_RATIOS: dict[str, float] = {
    "canary": 0.05,
    "early": 0.25,
    "general": 1.0,
}
DEFAULT_PAUSE_FAILURE_THRESHOLD: float = 0.10
DEFAULT_ADVANCE_MIN_PASS_RATE: float = 0.95
VALID_STATES: tuple[str, ...] = ("ACTIVE", "PAUSED", "COMPLETE")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_ring(ring: str) -> str:
    if not isinstance(ring, str) or ring not in RING_ORDER:
        raise ValueError(f"unknown ring {ring!r}; expected one of {RING_ORDER}")
    return ring


def _validate_fleet_size(fleet_size: int) -> int:
    if isinstance(fleet_size, bool) or not isinstance(fleet_size, int) or fleet_size <= 0:
        raise ValueError(f"fleet_size must be a positive int, got {fleet_size!r}")
    return fleet_size


def _validate_ratio(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number in (0, 1], got {value!r}")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0.0 or parsed > 1.0:
        raise ValueError(f"{name} must be a finite number in (0, 1], got {value!r}")
    return parsed


def _validate_threshold(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number in [0, 1], got {value!r}")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0 or parsed > 1.0:
        raise ValueError(f"{name} must be a finite number in [0, 1], got {value!r}")
    return parsed


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


def compute_cohort_target_count(
    fleet_size: int,
    ring: str,
    cohort_ratios: Mapping[str, float] | None = None,
) -> int:
    """Compute proportional cohort target count as ``math.ceil(fleet_size * ratio)``.

    Guarantees a floor of ``1`` for positive ``fleet_size`` and imposes zero
    fixed host-count ceilings.
    """
    valid_fleet = _validate_fleet_size(fleet_size)
    valid_ring = _validate_ring(ring)
    ratios = DEFAULT_COHORT_RATIOS if cohort_ratios is None else cohort_ratios
    if not isinstance(ratios, Mapping) or valid_ring not in ratios:
        raise ValueError(f"cohort_ratios missing entry for ring {valid_ring!r}")
    ratio = _validate_ratio(ratios[valid_ring], f"cohort_ratios[{valid_ring!r}]")
    return max(1, math.ceil(valid_fleet * ratio))


@dataclass(frozen=True)
class PauseFailureReceipt:
    """Structured receipt emitted when a rollout pauses due to failures."""

    ring: str
    failure_rate: float
    failed_count: int
    total_count: int
    reason: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ring": self.ring,
            "failure_rate": self.failure_rate,
            "failed_count": self.failed_count,
            "total_count": self.total_count,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PauseFailureReceipt:
        if not isinstance(data, Mapping):
            raise TypeError("failure_receipt must be a JSON object")
        required = ("ring", "failure_rate", "failed_count", "total_count", "reason", "timestamp_utc")
        for key in required:
            if key not in data:
                raise ValueError(f"failure_receipt missing required field: {key}")
        ring = _validate_ring(data["ring"])
        failure_rate = _validate_threshold(data["failure_rate"], "failure_receipt.failure_rate")
        failed_count = data["failed_count"]
        total_count = data["total_count"]
        if isinstance(failed_count, bool) or not isinstance(failed_count, int) or failed_count < 0:
            raise ValueError(f"failure_receipt.failed_count must be int >= 0, got {failed_count!r}")
        if isinstance(total_count, bool) or not isinstance(total_count, int) or total_count < 0:
            raise ValueError(f"failure_receipt.total_count must be int >= 0, got {total_count!r}")
        if not isinstance(data["reason"], str):
            raise TypeError("failure_receipt.reason must be a string")
        if not isinstance(data["timestamp_utc"], str) or not data["timestamp_utc"].strip():
            raise ValueError("failure_receipt.timestamp_utc must be a non-empty string")
        return cls(
            ring=ring,
            failure_rate=failure_rate,
            failed_count=failed_count,
            total_count=total_count,
            reason=data["reason"],
            timestamp_utc=data["timestamp_utc"],
        )


@dataclass(frozen=True)
class RingEvaluationResult:
    """Outcome of evaluating the active ring for advancement or pause."""

    state: str
    active_ring: str
    advanced: bool
    previous_ring: str
    cohort_target_count: int
    total_count: int
    passed_count: int
    failed_count: int
    failure_rate: float
    pass_rate: float
    reason: str
    failure_receipt: PauseFailureReceipt | None
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "active_ring": self.active_ring,
            "advanced": self.advanced,
            "previous_ring": self.previous_ring,
            "cohort_target_count": self.cohort_target_count,
            "total_count": self.total_count,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "failure_rate": self.failure_rate,
            "pass_rate": self.pass_rate,
            "reason": self.reason,
            "failure_receipt": (
                self.failure_receipt.to_dict() if self.failure_receipt is not None else None
            ),
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass
class RolloutState:
    """Persistent state for staged canary ring rollout."""

    schema_version: str = SCHEMA_VERSION
    state: str = "ACTIVE"
    active_ring: str = "canary"
    fleet_size: int = 1
    cohort_ratios: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_COHORT_RATIOS))
    pause_failure_threshold: float = DEFAULT_PAUSE_FAILURE_THRESHOLD
    advance_min_pass_rate: float = DEFAULT_ADVANCE_MIN_PASS_RATE
    receipts: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {ring: [] for ring in RING_ORDER}
    )
    failure_receipt: PauseFailureReceipt | None = None
    pause_reason: str = ""
    updated_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "state": self.state,
            "active_ring": self.active_ring,
            "fleet_size": self.fleet_size,
            "cohort_ratios": dict(self.cohort_ratios),
            "pause_failure_threshold": self.pause_failure_threshold,
            "advance_min_pass_rate": self.advance_min_pass_rate,
            "receipts": {ring: list(self.receipts.get(ring, [])) for ring in RING_ORDER},
            "failure_receipt": (
                self.failure_receipt.to_dict() if self.failure_receipt is not None else None
            ),
            "pause_reason": self.pause_reason,
            "updated_utc": self.updated_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RolloutState:
        if not isinstance(data, Mapping):
            raise TypeError("rollout state must be a JSON object")
        required = (
            "schema_version",
            "state",
            "active_ring",
            "fleet_size",
            "cohort_ratios",
            "pause_failure_threshold",
            "advance_min_pass_rate",
            "receipts",
            "failure_receipt",
            "pause_reason",
            "updated_utc",
        )
        for key in required:
            if key not in data:
                raise ValueError(f"rollout state missing required field: {key}")

        schema_version = data["schema_version"]
        if not isinstance(schema_version, str) or not schema_version.strip():
            raise ValueError("schema_version must be a non-empty string")

        state = data["state"]
        if not isinstance(state, str) or state not in VALID_STATES:
            raise ValueError(f"state must be one of {VALID_STATES}, got {state!r}")

        active_ring = _validate_ring(data["active_ring"])
        fleet_size = _validate_fleet_size(data["fleet_size"])

        raw_ratios = data["cohort_ratios"]
        if not isinstance(raw_ratios, Mapping):
            raise TypeError("cohort_ratios must be a JSON object")
        cohort_ratios: dict[str, float] = {}
        for ring in RING_ORDER:
            if ring not in raw_ratios:
                raise ValueError(f"cohort_ratios missing required ring: {ring}")
            cohort_ratios[ring] = _validate_ratio(raw_ratios[ring], f"cohort_ratios[{ring!r}]")

        pause_failure_threshold = _validate_threshold(
            data["pause_failure_threshold"], "pause_failure_threshold"
        )
        advance_min_pass_rate = _validate_threshold(
            data["advance_min_pass_rate"], "advance_min_pass_rate"
        )

        raw_receipts = data["receipts"]
        if not isinstance(raw_receipts, Mapping):
            raise TypeError("receipts must be a JSON object")
        receipts: dict[str, list[dict[str, Any]]] = {}
        for ring in RING_ORDER:
            ring_items = raw_receipts.get(ring, [])
            if not isinstance(ring_items, list):
                raise TypeError(f"receipts[{ring!r}] must be a list")
            cleaned_items: list[dict[str, Any]] = []
            for item in ring_items:
                if not isinstance(item, Mapping) or "ok" not in item or not isinstance(item["ok"], bool):
                    raise ValueError(f"receipts[{ring!r}] entries must be objects with boolean 'ok'")
                cleaned_items.append(dict(item))
            receipts[ring] = cleaned_items

        raw_failure = data["failure_receipt"]
        failure_receipt = (
            PauseFailureReceipt.from_dict(raw_failure) if raw_failure is not None else None
        )

        pause_reason = data["pause_reason"]
        if not isinstance(pause_reason, str):
            raise TypeError("pause_reason must be a string")

        updated_utc = data["updated_utc"]
        if not isinstance(updated_utc, str) or not updated_utc.strip():
            raise ValueError("updated_utc must be a non-empty string")

        return cls(
            schema_version=schema_version,
            state=state,
            active_ring=active_ring,
            fleet_size=fleet_size,
            cohort_ratios=cohort_ratios,
            pause_failure_threshold=pause_failure_threshold,
            advance_min_pass_rate=advance_min_pass_rate,
            receipts=receipts,
            failure_receipt=failure_receipt,
            pause_reason=pause_reason,
            updated_utc=updated_utc,
        )


def save_rollout_state(path: Path | str, state: RolloutState) -> None:
    """Atomically persist *state* as JSON to *path*."""
    target = Path(path)
    state.updated_utc = _utc_now_iso()
    atomic_write_json(target, state.to_dict(), indent=2, sort_keys=True)


def load_rollout_state(path: Path | str) -> RolloutState:
    """Load and strictly validate a persisted rollout state JSON file.

    Raises ``ValueError`` fail-closed on corrupt, truncated, wrong-type, or
    missing-field JSON.
    """
    target = Path(path)
    try:
        raw_text = target.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError(f"failed to read rollout state at {target}: {exc}") from exc
    if not raw_text.strip():
        raise ValueError(f"rollout state file is empty: {target}")
    try:
        payload = json.loads(raw_text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"corrupt rollout state JSON at {target}: {exc}") from exc
    try:
        return RolloutState.from_dict(payload)
    except TypeError as exc:
        raise ValueError(str(exc)) from exc


class CanaryRingController:
    """Manages staged canary ring rollout state, evaluation, and pause gates."""

    def __init__(
        self,
        *,
        fleet_size: int,
        cohort_ratios: Mapping[str, float] | None = None,
        pause_failure_threshold: float = DEFAULT_PAUSE_FAILURE_THRESHOLD,
        advance_min_pass_rate: float = DEFAULT_ADVANCE_MIN_PASS_RATE,
        state: RolloutState | None = None,
        state_path: Path | str | None = None,
    ) -> None:
        self.state_path: Path | None = Path(state_path) if state_path is not None else None
        if state is not None:
            self.state = state
        else:
            valid_fleet = _validate_fleet_size(fleet_size)
            ratios = dict(DEFAULT_COHORT_RATIOS if cohort_ratios is None else cohort_ratios)
            for ring in RING_ORDER:
                if ring not in ratios:
                    raise ValueError(f"cohort_ratios missing required ring: {ring}")
                ratios[ring] = _validate_ratio(ratios[ring], f"cohort_ratios[{ring!r}]")
            threshold = _validate_threshold(pause_failure_threshold, "pause_failure_threshold")
            min_pass = _validate_threshold(advance_min_pass_rate, "advance_min_pass_rate")
            self.state = RolloutState(
                fleet_size=valid_fleet,
                cohort_ratios=ratios,
                pause_failure_threshold=threshold,
                advance_min_pass_rate=min_pass,
            )

    @classmethod
    def from_path(cls, path: Path | str) -> CanaryRingController:
        state = load_rollout_state(path)
        return cls(
            fleet_size=state.fleet_size,
            cohort_ratios=state.cohort_ratios,
            pause_failure_threshold=state.pause_failure_threshold,
            advance_min_pass_rate=state.advance_min_pass_rate,
            state=state,
            state_path=path,
        )

    def _persist_if_configured(self) -> None:
        if self.state_path is not None:
            save_rollout_state(self.state_path, self.state)

    def save(self, path: Path | str | None = None) -> None:
        target = Path(path) if path is not None else self.state_path
        if target is None:
            raise ValueError("no state_path configured for save()")
        save_rollout_state(target, self.state)

    def record_receipt(
        self,
        ring: str,
        *,
        ok: bool,
        receipt_id: str = "",
        version: str = "",
        host_id: str = "",
        timestamp_utc: str | None = None,
        error: str = "",
        repo: str = "",
        rolled_back: bool = False,
    ) -> dict[str, Any]:
        """Record an activation receipt observation for *ring*."""
        valid_ring = _validate_ring(ring)
        if not isinstance(ok, bool):
            raise TypeError(f"ok must be a bool, got {ok!r}")
        entry: dict[str, Any] = {
            "ring": valid_ring,
            "ok": ok,
            "receipt_id": str(receipt_id or ""),
            "version": str(version or ""),
            "host_id": str(host_id or ""),
            "repo": str(repo or ""),
            "rolled_back": bool(rolled_back),
            "timestamp_utc": (
                str(timestamp_utc).strip() if timestamp_utc and str(timestamp_utc).strip() else _utc_now_iso()
            ),
            "error": str(error or ""),
        }
        self.state.receipts.setdefault(valid_ring, []).append(entry)
        self.state.updated_utc = _utc_now_iso()
        self._persist_if_configured()
        return entry

    def convergence_report(
        self,
        *,
        target_version: str = "",
        default_repo: str = "fractalpus",
        nodes: Sequence[RingNodeStatus | Mapping[str, Any]] | None = None,
    ) -> RingConvergenceReport:
        """Build a ``RingConvergenceReport`` for the current rollout state."""
        resolved_target = str(target_version or "").strip()
        if not resolved_target:
            for ring in RING_ORDER:
                for entry in self.state.receipts.get(ring, []):
                    ver = str(entry.get("version") or "").strip()
                    if ver:
                        resolved_target = ver
                        break
                if resolved_target:
                    break
        if not resolved_target:
            resolved_target = "unknown"

        report_nodes = (
            nodes
            if nodes is not None
            else nodes_from_rollout_receipts(
                self.state.receipts,
                target_version=resolved_target,
                default_repo=default_repo,
            )
        )
        return build_ring_convergence_report(
            report_nodes,
            target_version=resolved_target,
            active_ring=self.state.active_ring,
        )

    def is_cohort_eligible(self, ring: str) -> bool:
        """Return whether *ring* is currently eligible to receive rollouts."""
        valid_ring = _validate_ring(ring)
        if self.state.state == "PAUSED":
            return False
        if self.state.state == "COMPLETE":
            return True
        active_idx = RING_ORDER.index(self.state.active_ring)
        target_idx = RING_ORDER.index(valid_ring)
        return target_idx <= active_idx

    def pause(
        self,
        reason: str,
        *,
        ring: str | None = None,
        failure_rate: float = 0.0,
        failed_count: int = 0,
        total_count: int = 0,
    ) -> PauseFailureReceipt:
        """Manually or automatically pause the rollout with a failure receipt."""
        target_ring = _validate_ring(self.state.active_ring if ring is None else ring)
        clean_reason = str(reason or "").strip() or "paused"
        receipt = PauseFailureReceipt(
            ring=target_ring,
            failure_rate=_validate_threshold(failure_rate, "failure_rate"),
            failed_count=max(0, int(failed_count)),
            total_count=max(0, int(total_count)),
            reason=clean_reason,
            timestamp_utc=_utc_now_iso(),
        )
        self.state.state = "PAUSED"
        self.state.pause_reason = clean_reason
        self.state.failure_receipt = receipt
        self.state.updated_utc = receipt.timestamp_utc
        self._persist_if_configured()
        return receipt

    def resume(self, *, reason: str = "", reset_ring_receipts: bool = False) -> None:
        """Resume a paused rollout back to ``ACTIVE``."""
        if reset_ring_receipts:
            self.state.receipts[self.state.active_ring] = []
        self.state.state = "ACTIVE"
        self.state.pause_reason = str(reason or "").strip()
        self.state.failure_receipt = None
        self.state.updated_utc = _utc_now_iso()
        self._persist_if_configured()

    def evaluate_and_advance(self) -> RingEvaluationResult:
        """Evaluate the active ring against pause and advancement thresholds."""
        now_utc = _utc_now_iso()
        ring = self.state.active_ring
        entries = self.state.receipts.get(ring, [])
        total = len(entries)
        passed = sum(1 for item in entries if item.get("ok") is True)
        failed = total - passed
        failure_rate = (failed / total) if total > 0 else 0.0
        pass_rate = (passed / total) if total > 0 else 0.0
        target_count = compute_cohort_target_count(
            self.state.fleet_size, ring, self.state.cohort_ratios
        )

        if self.state.state == "PAUSED":
            return RingEvaluationResult(
                state="PAUSED",
                active_ring=ring,
                advanced=False,
                previous_ring=ring,
                cohort_target_count=target_count,
                total_count=total,
                passed_count=passed,
                failed_count=failed,
                failure_rate=failure_rate,
                pass_rate=pass_rate,
                reason=self.state.pause_reason or "rollout is paused",
                failure_receipt=self.state.failure_receipt,
                timestamp_utc=now_utc,
            )

        if total > 0 and failure_rate >= self.state.pause_failure_threshold:
            reason = (
                f"ring {ring!r} failure_rate={failure_rate:.4f} reached "
                f"pause_failure_threshold={self.state.pause_failure_threshold:.4f} "
                f"({failed}/{total} failed)"
            )
            failure_receipt = self.pause(
                reason,
                ring=ring,
                failure_rate=failure_rate,
                failed_count=failed,
                total_count=total,
            )
            return RingEvaluationResult(
                state="PAUSED",
                active_ring=ring,
                advanced=False,
                previous_ring=ring,
                cohort_target_count=target_count,
                total_count=total,
                passed_count=passed,
                failed_count=failed,
                failure_rate=failure_rate,
                pass_rate=pass_rate,
                reason=reason,
                failure_receipt=failure_receipt,
                timestamp_utc=failure_receipt.timestamp_utc,
            )

        if total < target_count:
            reason = (
                f"ring {ring!r} awaiting sample size: {total}/{target_count} receipts recorded"
            )
            return RingEvaluationResult(
                state=self.state.state,
                active_ring=ring,
                advanced=False,
                previous_ring=ring,
                cohort_target_count=target_count,
                total_count=total,
                passed_count=passed,
                failed_count=failed,
                failure_rate=failure_rate,
                pass_rate=pass_rate,
                reason=reason,
                failure_receipt=None,
                timestamp_utc=now_utc,
            )

        if ring == "canary":
            can_advance = failed == 0
            if can_advance:
                self.state.active_ring = "early"
                self.state.updated_utc = now_utc
                self._persist_if_configured()
                return RingEvaluationResult(
                    state=self.state.state,
                    active_ring="early",
                    advanced=True,
                    previous_ring="canary",
                    cohort_target_count=target_count,
                    total_count=total,
                    passed_count=passed,
                    failed_count=failed,
                    failure_rate=failure_rate,
                    pass_rate=pass_rate,
                    reason=f"canary ring 100% green ({passed}/{total}); advanced to 'early'",
                    failure_receipt=None,
                    timestamp_utc=now_utc,
                )
            reason = f"canary ring requires 100% pass rate to advance ({passed}/{total} passed)"
            return RingEvaluationResult(
                state=self.state.state,
                active_ring=ring,
                advanced=False,
                previous_ring=ring,
                cohort_target_count=target_count,
                total_count=total,
                passed_count=passed,
                failed_count=failed,
                failure_rate=failure_rate,
                pass_rate=pass_rate,
                reason=reason,
                failure_receipt=None,
                timestamp_utc=now_utc,
            )

        if ring == "early":
            if pass_rate >= self.state.advance_min_pass_rate:
                self.state.active_ring = "general"
                self.state.updated_utc = now_utc
                self._persist_if_configured()
                return RingEvaluationResult(
                    state=self.state.state,
                    active_ring="general",
                    advanced=True,
                    previous_ring="early",
                    cohort_target_count=target_count,
                    total_count=total,
                    passed_count=passed,
                    failed_count=failed,
                    failure_rate=failure_rate,
                    pass_rate=pass_rate,
                    reason=(
                        f"early ring pass_rate={pass_rate:.4f} >= "
                        f"{self.state.advance_min_pass_rate:.4f}; advanced to 'general'"
                    ),
                    failure_receipt=None,
                    timestamp_utc=now_utc,
                )
            reason = (
                f"early ring pass_rate={pass_rate:.4f} below "
                f"advance_min_pass_rate={self.state.advance_min_pass_rate:.4f}"
            )
            return RingEvaluationResult(
                state=self.state.state,
                active_ring=ring,
                advanced=False,
                previous_ring=ring,
                cohort_target_count=target_count,
                total_count=total,
                passed_count=passed,
                failed_count=failed,
                failure_rate=failure_rate,
                pass_rate=pass_rate,
                reason=reason,
                failure_receipt=None,
                timestamp_utc=now_utc,
            )

        # ring == "general"
        if pass_rate >= self.state.advance_min_pass_rate:
            self.state.state = "COMPLETE"
            self.state.updated_utc = now_utc
            self._persist_if_configured()
            return RingEvaluationResult(
                state="COMPLETE",
                active_ring="general",
                advanced=False,
                previous_ring="general",
                cohort_target_count=target_count,
                total_count=total,
                passed_count=passed,
                failed_count=failed,
                failure_rate=failure_rate,
                pass_rate=pass_rate,
                reason=f"general ring complete ({passed}/{total} passed)",
                failure_receipt=None,
                timestamp_utc=now_utc,
            )

        return RingEvaluationResult(
            state=self.state.state,
            active_ring="general",
            advanced=False,
            previous_ring="general",
            cohort_target_count=target_count,
            total_count=total,
            passed_count=passed,
            failed_count=failed,
            failure_rate=failure_rate,
            pass_rate=pass_rate,
            reason=(
                f"general ring pass_rate={pass_rate:.4f} below "
                f"advance_min_pass_rate={self.state.advance_min_pass_rate:.4f}"
            ),
            failure_receipt=None,
            timestamp_utc=now_utc,
        )


def evaluate_activation_receipt_dict(
    receipt: dict[str, Any],
    *,
    ring: str = "canary",
    fleet_size: int | None = None,
    state_path: Path | str | None = None,
) -> dict[str, Any]:
    """Record an activation receipt dict into a ring controller and evaluate it."""
    if not isinstance(receipt, dict):
        raise TypeError("receipt must be a dict")
    valid_ring = _validate_ring(ring)
    tier1_ok = receipt.get("tier1_canary_ok")
    if isinstance(tier1_ok, bool):
        ok = tier1_ok
    else:
        ok = bool(receipt.get("provenance_ok", True))

    if state_path is not None and Path(state_path).is_file():
        controller = CanaryRingController.from_path(state_path)
    else:
        resolved_fleet = _validate_fleet_size(fleet_size if fleet_size is not None else 1)
        controller = CanaryRingController(fleet_size=resolved_fleet, state_path=state_path)

    controller.record_receipt(
        valid_ring,
        ok=ok,
        receipt_id=str(receipt.get("receipt_sha256") or ""),
        version=str(receipt.get("activated_version") or ""),
        host_id=str(receipt.get("host_id") or ""),
        timestamp_utc=str(receipt.get("activated_utc") or "").strip() or None,
        error="" if ok else str(receipt.get("error") or "tier1_canary_ok=False"),
    )
    return controller.evaluate_and_advance().to_dict()


def run_rollback_verification(
    *,
    fleet_size: int,
    target_epoch: Any,
    target_version: str,
    baseline_epoch: int = 1,
    baseline_version: str = "0.0.0",
    cohort_ratios: Mapping[str, float] | None = None,
    pause_failure_threshold: float = DEFAULT_PAUSE_FAILURE_THRESHOLD,
    advance_min_pass_rate: float = DEFAULT_ADVANCE_MIN_PASS_RATE,
    ring_outcomes: Mapping[str, Sequence[bool]] | None = None,
    state_path: Path | str | None = None,
) -> dict[str, Any]:
    """Lazily delegate staged rollback verification to ``canary_ring_rollback_verifier``."""
    from fractalpus.upgrade_cells.canary_ring_rollback_verifier import (
        verify_multi_ring_canary_rollback,
    )

    return verify_multi_ring_canary_rollback(
        fleet_size=fleet_size,
        target_epoch=target_epoch,
        target_version=target_version,
        baseline_epoch=baseline_epoch,
        baseline_version=baseline_version,
        cohort_ratios=cohort_ratios,
        pause_failure_threshold=pause_failure_threshold,
        advance_min_pass_rate=advance_min_pass_rate,
        ring_outcomes=ring_outcomes,
        state_path=state_path,
    ).to_dict()
