"""Deterministic-first modality router with strict budgets and receipts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
import math
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any, Callable
import uuid

if TYPE_CHECKING:
    from fractalpus.routing_economy import RoutingEconomy

__all__ = [
    "ModalityTier",
    "DEFAULT_MODALITY_ORDER",
    "ModalityOutcome",
    "ModalityBudget",
    "DEFAULT_MODALITY_BUDGETS",
    "ModalityRoutingError",
    "ModalityAttemptResult",
    "ModalityEscalationStep",
    "ModalityRouteRequest",
    "ModalityRouteReceipt",
    "ModalityAdapter",
    "ModalityRouter",
]


def _validate_non_negative_finite(value: Any, name: str) -> float:
    """Validate that *value* is a finite, non-negative, non-bool number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(
            f"{name} must be a finite non-negative number, got {value!r}"
        ) from exc
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return numeric


class ModalityTier(str, Enum):
    """Ordered execution tiers from deterministic fast-path to System 2 LLM."""

    CLI_API = "cli_api"
    BROWSER_DOM_UIA = "browser_dom_uia"
    CUL_DIRTY_TILE_VISION = "cul_dirty_tile_vision"
    SYSTEM2_LLM = "system2_llm"


DEFAULT_MODALITY_ORDER: tuple[ModalityTier, ...] = (
    ModalityTier.CLI_API,
    ModalityTier.BROWSER_DOM_UIA,
    ModalityTier.CUL_DIRTY_TILE_VISION,
    ModalityTier.SYSTEM2_LLM,
)


class ModalityOutcome(str, Enum):
    """Possible outcomes for a single modality tier attempt."""

    SUCCESS = "success"
    DECLINED = "declined"
    ERROR = "error"
    BUDGET_EXCEEDED = "budget_exceeded"
    DISABLED = "disabled"
    UNREGISTERED = "unregistered"


@dataclass
class ModalityBudget:
    """Latency, cost, and enablement limits for a modality tier."""

    max_latency_ms: float
    max_cost_units: float
    enabled: bool = True

    def __post_init__(self) -> None:
        self.max_latency_ms = _validate_non_negative_finite(
            self.max_latency_ms, "max_latency_ms"
        )
        self.max_cost_units = _validate_non_negative_finite(
            self.max_cost_units, "max_cost_units"
        )
        if not isinstance(self.enabled, bool):
            raise ValueError(f"enabled must be a bool, got {self.enabled!r}")


DEFAULT_MODALITY_BUDGETS: dict[ModalityTier, ModalityBudget] = {
    ModalityTier.CLI_API: ModalityBudget(max_latency_ms=5.0, max_cost_units=1.0),
    ModalityTier.BROWSER_DOM_UIA: ModalityBudget(
        max_latency_ms=50.0, max_cost_units=10.0
    ),
    ModalityTier.CUL_DIRTY_TILE_VISION: ModalityBudget(
        max_latency_ms=250.0, max_cost_units=50.0
    ),
    ModalityTier.SYSTEM2_LLM: ModalityBudget(
        max_latency_ms=15000.0, max_cost_units=500.0
    ),
}


class ModalityRoutingError(RuntimeError):
    """Raised when route_or_raise fails to complete via any modality tier."""


@dataclass
class ModalityAttemptResult:
    """Result returned by a modality tier adapter."""

    tier: ModalityTier
    outcome: ModalityOutcome
    payload: dict[str, Any] | None = None
    reason: str = ""
    error_type: str | None = None
    error_message: str | None = None
    latency_ms: float = 0.0
    cost_units: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier.value if isinstance(self.tier, Enum) else self.tier,
            "outcome": (
                self.outcome.value if isinstance(self.outcome, Enum) else self.outcome
            ),
            "payload": self.payload,
            "reason": self.reason,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "latency_ms": self.latency_ms,
            "cost_units": self.cost_units,
        }


@dataclass
class ModalityEscalationStep:
    """Structured record of one tier decision or attempt in an escalation chain."""

    tier: str
    outcome: str
    reason: str
    latency_ms: float
    cost_units: float
    error_type: str | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "outcome": self.outcome,
            "reason": self.reason,
            "latency_ms": self.latency_ms,
            "cost_units": self.cost_units,
            "error_type": self.error_type,
            "error_message": self.error_message,
        }


@dataclass
class ModalityRouteRequest:
    """Request routed across modality tiers in strict default order."""

    task_id: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    allow_system2_fallback: bool = True
    max_total_cost_units: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModalityRouteReceipt:
    """Complete audit receipt produced by ModalityRouter.route."""

    receipt_id: str
    timestamp_utc: str
    task_id: str
    action: str
    modality_selected: str | None
    escalation_chain: list[dict[str, Any]]
    escalation_reason: str
    latency_ms: float
    cost_units: float
    hit_or_miss: str
    fallback_to_system2: bool
    success: bool
    payload: dict[str, Any] | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "task_id": self.task_id,
            "action": self.action,
            "modality_selected": self.modality_selected,
            "escalation_chain": [dict(step) for step in self.escalation_chain],
            "escalation_reason": self.escalation_reason,
            "latency_ms": self.latency_ms,
            "cost_units": self.cost_units,
            "hit_or_miss": self.hit_or_miss,
            "fallback_to_system2": self.fallback_to_system2,
            "success": self.success,
            "payload": self.payload,
            "errors": [dict(err) for err in self.errors],
        }


ModalityAdapter = Callable[[ModalityRouteRequest], ModalityAttemptResult]


class ModalityRouter:
    """Routes requests across deterministic-first tiers with strict budget enforcement."""

    def __init__(
        self,
        adapters: dict[ModalityTier, ModalityAdapter] | None = None,
        budgets: dict[ModalityTier, ModalityBudget] | None = None,
        receipt_log_path: Path | str | None = None,
        clock: Callable[[], float] | None = None,
        economy: RoutingEconomy | None = None,
    ) -> None:
        self._adapters: dict[ModalityTier, ModalityAdapter] = {}
        self._budgets: dict[ModalityTier, ModalityBudget] = {
            tier: ModalityBudget(
                max_latency_ms=budget.max_latency_ms,
                max_cost_units=budget.max_cost_units,
                enabled=budget.enabled,
            )
            for tier, budget in DEFAULT_MODALITY_BUDGETS.items()
        }
        self._receipt_log_path = (
            Path(receipt_log_path) if receipt_log_path is not None else None
        )
        if clock is not None and not callable(clock):
            raise TypeError(f"clock must be callable, got {type(clock).__name__}")
        self._clock: Callable[[], float] = clock if clock is not None else time.perf_counter
        self._economy: RoutingEconomy | None = economy

        if adapters is not None:
            for tier, adapter in adapters.items():
                self.register_adapter(tier, adapter)

        if budgets is not None:
            for tier, budget in budgets.items():
                self.set_budget(tier, budget)

    def register_adapter(self, tier: ModalityTier, adapter: ModalityAdapter) -> None:
        if not isinstance(tier, ModalityTier):
            raise TypeError(
                f"tier must be a ModalityTier, got {type(tier).__name__}"
            )
        if not callable(adapter):
            raise TypeError(
                f"adapter for tier '{tier.value}' must be callable, got {type(adapter).__name__}"
            )
        self._adapters[tier] = adapter

    def set_budget(self, tier: ModalityTier, budget: ModalityBudget) -> None:
        if not isinstance(tier, ModalityTier):
            raise TypeError(
                f"tier must be a ModalityTier, got {type(tier).__name__}"
            )
        if not isinstance(budget, ModalityBudget):
            raise TypeError(
                f"budget for tier '{tier.value}' must be a ModalityBudget, got {type(budget).__name__}"
            )
        self._budgets[tier] = ModalityBudget(
            max_latency_ms=budget.max_latency_ms,
            max_cost_units=budget.max_cost_units,
            enabled=budget.enabled,
        )

    def route(self, request: ModalityRouteRequest) -> ModalityRouteReceipt:
        if type(request.allow_system2_fallback) is not bool:
            raise ValueError(
                f"allow_system2_fallback must be a bool, got {request.allow_system2_fallback!r}"
            )
        allow_system2_fallback = request.allow_system2_fallback
        max_total_cost: float | None = None
        if request.max_total_cost_units is not None:
            max_total_cost = _validate_non_negative_finite(
                request.max_total_cost_units, "max_total_cost_units"
            )

        route_start = float(self._clock())
        escalation_chain: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        cumulative_cost = 0.0
        modality_selected: str | None = None
        success = False
        payload: dict[str, Any] | None = None
        hit_or_miss = "miss"
        fallback_to_system2 = False
        system2_attempted = False

        def record_failure(
            tier: ModalityTier,
            outcome: ModalityOutcome,
            reason: str,
            latency_ms: float = 0.0,
            cost_units: float = 0.0,
            error_type: str | None = None,
            error_message: str | None = None,
        ) -> None:
            step = ModalityEscalationStep(
                tier=tier.value,
                outcome=outcome.value,
                reason=reason,
                latency_ms=latency_ms,
                cost_units=cost_units,
                error_type=error_type,
                error_message=error_message,
            )
            step_dict = step.to_dict()
            escalation_chain.append(step_dict)
            errors.append(dict(step_dict))

        for tier in DEFAULT_MODALITY_ORDER:
            if tier == ModalityTier.SYSTEM2_LLM and not allow_system2_fallback:
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.DISABLED,
                    reason="system2_fallback_disallowed_by_request",
                )
                continue

            budget = self._budgets[tier]
            if not budget.enabled:
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.DISABLED,
                    reason=f"tier '{tier.value}' is disabled by budget configuration",
                )
                continue

            adapter = self._adapters.get(tier)
            if adapter is None:
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.UNREGISTERED,
                    reason=f"no adapter registered for tier '{tier.value}'",
                )
                continue

            if max_total_cost is not None and cumulative_cost >= max_total_cost:
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.BUDGET_EXCEEDED,
                    reason=(
                        f"cumulative cost {cumulative_cost} already reached "
                        f"max_total_cost_units {max_total_cost} before invoking "
                        f"tier '{tier.value}'"
                    ),
                )
                continue

            if tier == ModalityTier.SYSTEM2_LLM:
                system2_attempted = True

            tier_start = float(self._clock())
            try:
                result = adapter(request)
            except Exception as exc:
                measured_ms = max(0.0, (float(self._clock()) - tier_start) * 1000.0)
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.ERROR,
                    reason=f"adapter raised {type(exc).__name__}: {exc}",
                    latency_ms=measured_ms,
                    cost_units=0.0,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
                continue

            measured_ms = max(0.0, (float(self._clock()) - tier_start) * 1000.0)

            if result is None or not isinstance(result, ModalityAttemptResult):
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.ERROR,
                    reason=(
                        f"adapter for tier '{tier.value}' returned "
                        f"{type(result).__name__}, expected ModalityAttemptResult"
                    ),
                    latency_ms=measured_ms,
                    error_type="MalformedAdapterResult",
                    error_message=f"got {type(result).__name__}",
                )
                continue

            try:
                reported_latency_ms = _validate_non_negative_finite(
                    result.latency_ms, "result.latency_ms"
                )
                tier_cost = _validate_non_negative_finite(
                    result.cost_units, "result.cost_units"
                )
            except ValueError as exc:
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.ERROR,
                    reason=f"adapter for tier '{tier.value}' returned invalid metrics: {exc}",
                    latency_ms=measured_ms,
                    error_type="MalformedAdapterResult",
                    error_message=str(exc),
                )
                continue

            effective_latency_ms = max(measured_ms, reported_latency_ms)
            cumulative_cost += tier_cost

            if not (isinstance(result.tier, ModalityTier) and result.tier is tier):
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.ERROR,
                    reason=(
                        f"adapter returned mismatched tier {result.tier!r} "
                        f"for requested tier '{tier.value}'"
                    ),
                    latency_ms=effective_latency_ms,
                    cost_units=tier_cost,
                    error_type="TierMismatchError",
                    error_message=f"expected {tier.value}, got {result.tier!r}",
                )
                continue

            if not isinstance(result.outcome, ModalityOutcome):
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.ERROR,
                    reason=(
                        f"adapter for tier '{tier.value}' returned invalid outcome "
                        f"{result.outcome!r}"
                    ),
                    latency_ms=effective_latency_ms,
                    cost_units=tier_cost,
                    error_type="MalformedAdapterResult",
                    error_message=f"invalid outcome {result.outcome!r}",
                )
                continue

            if result.payload is not None and not isinstance(result.payload, dict):
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.ERROR,
                    reason=(
                        f"adapter for tier '{tier.value}' returned payload of type "
                        f"{type(result.payload).__name__}, expected dict or None"
                    ),
                    latency_ms=effective_latency_ms,
                    cost_units=tier_cost,
                    error_type="MalformedAdapterResult",
                    error_message=f"invalid payload type {type(result.payload).__name__}",
                )
                continue

            if effective_latency_ms > budget.max_latency_ms:
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.BUDGET_EXCEEDED,
                    reason=(
                        f"tier '{tier.value}' latency {effective_latency_ms:.3f}ms "
                        f"exceeded budget {budget.max_latency_ms:.3f}ms"
                    ),
                    latency_ms=effective_latency_ms,
                    cost_units=tier_cost,
                    error_type=result.error_type,
                    error_message=result.error_message,
                )
                continue

            if tier_cost > budget.max_cost_units:
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.BUDGET_EXCEEDED,
                    reason=(
                        f"tier '{tier.value}' cost {tier_cost} exceeded "
                        f"budget {budget.max_cost_units}"
                    ),
                    latency_ms=effective_latency_ms,
                    cost_units=tier_cost,
                    error_type=result.error_type,
                    error_message=result.error_message,
                )
                continue

            if max_total_cost is not None and cumulative_cost > max_total_cost:
                record_failure(
                    tier=tier,
                    outcome=ModalityOutcome.BUDGET_EXCEEDED,
                    reason=(
                        f"cumulative cost {cumulative_cost} exceeded "
                        f"max_total_cost_units {max_total_cost} after tier '{tier.value}'"
                    ),
                    latency_ms=effective_latency_ms,
                    cost_units=tier_cost,
                    error_type=result.error_type,
                    error_message=result.error_message,
                )
                continue

            if result.outcome != ModalityOutcome.SUCCESS:
                reason = (
                    result.reason.strip()
                    if isinstance(result.reason, str) and result.reason.strip()
                    else f"tier '{tier.value}' returned outcome '{result.outcome.value}'"
                )
                record_failure(
                    tier=tier,
                    outcome=result.outcome,
                    reason=reason,
                    latency_ms=effective_latency_ms,
                    cost_units=tier_cost,
                    error_type=result.error_type,
                    error_message=result.error_message,
                )
                continue

            success_reason = (
                result.reason.strip()
                if isinstance(result.reason, str) and result.reason.strip()
                else f"succeeded via tier '{tier.value}'"
            )
            step = ModalityEscalationStep(
                tier=tier.value,
                outcome=ModalityOutcome.SUCCESS.value,
                reason=success_reason,
                latency_ms=effective_latency_ms,
                cost_units=tier_cost,
            )
            escalation_chain.append(step.to_dict())
            modality_selected = tier.value
            success = True
            payload = result.payload
            hit_or_miss = (
                "fallback_hit" if tier == ModalityTier.SYSTEM2_LLM else "hit"
            )
            fallback_to_system2 = tier == ModalityTier.SYSTEM2_LLM
            break

        if not success:
            fallback_to_system2 = system2_attempted

        measured_total_ms = max(0.0, (float(self._clock()) - route_start) * 1000.0)
        step_latency_total = sum(step["latency_ms"] for step in escalation_chain)
        total_latency_ms = max(measured_total_ms, step_latency_total)

        escalation_reason = (
            "; ".join(
                f"{e['tier']}:{e['outcome']}:{e['reason']}" for e in errors
            )
            if errors
            else ""
        )

        receipt = ModalityRouteReceipt(
            receipt_id=uuid.uuid4().hex,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            task_id=request.task_id,
            action=request.action,
            modality_selected=modality_selected,
            escalation_chain=escalation_chain,
            escalation_reason=escalation_reason,
            latency_ms=total_latency_ms,
            cost_units=cumulative_cost,
            hit_or_miss=hit_or_miss,
            fallback_to_system2=fallback_to_system2,
            success=success,
            payload=payload,
            errors=errors,
        )

        if self._receipt_log_path is not None:
            self._receipt_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._receipt_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(receipt.to_dict(), sort_keys=True) + "\n")

        if self._economy is not None:
            telemetry = self.export_economy_telemetry(receipt)
            task_ctx: dict[str, Any] = {
                "task_id": request.task_id,
                "action": request.action,
                "metadata": dict(request.metadata) if request.metadata else {},
            }
            self._economy.record_outcome(
                task_ctx,
                arm_id=telemetry["arm_id"],
                quality=telemetry["quality"],
                cost_units=telemetry["cost_units"],
            )

        return receipt

    @staticmethod
    def _resolve_economy_arm(
        modality_selected: str | None, fallback_to_system2: bool
    ) -> tuple[str, str]:
        """Map a modality tier to (arm_id, harness) for RoutingEconomy telemetry."""
        if modality_selected == ModalityTier.SYSTEM2_LLM.value or (
            modality_selected is None and fallback_to_system2
        ):
            return ("gemini_hydrogen_medium", "gemini")
        return ("local_jev_rule", "local_jev")

    def export_economy_telemetry(
        self, receipt: ModalityRouteReceipt
    ) -> dict[str, Any]:
        """Export structured cost-quality telemetry from a ModalityRouteReceipt."""
        arm_id, harness = self._resolve_economy_arm(
            receipt.modality_selected, receipt.fallback_to_system2
        )
        return {
            "arm_id": arm_id,
            "harness": harness,
            "quality": 1.0 if receipt.success else 0.0,
            "cost_units": float(receipt.cost_units),
            "latency_ms": float(receipt.latency_ms),
            "success": bool(receipt.success),
            "modality_selected": receipt.modality_selected,
            "fallback_to_system2": bool(receipt.fallback_to_system2),
            "receipt_id": receipt.receipt_id,
            "task_id": receipt.task_id,
            "action": receipt.action,
        }

    def route_or_raise(self, request: ModalityRouteRequest) -> ModalityRouteReceipt:
        receipt = self.route(request)
        if not receipt.success:
            summary = "; ".join(
                f"{e['tier']}:{e['outcome']}:{e['reason']}" for e in receipt.errors
            )
            raise ModalityRoutingError(
                f"Failed to route task '{request.task_id}' action '{request.action}': "
                f"{summary or 'no tier succeeded'}"
            )
        if self._economy is not None:
            telemetry = self.export_economy_telemetry(receipt)
            task_ctx: dict[str, Any] = {
                "task_id": request.task_id,
                "action": request.action,
                "metadata": dict(request.metadata) if request.metadata else {},
            }
            self._economy.record_outcome(
                task_ctx,
                arm_id=telemetry["arm_id"],
                quality=telemetry["quality"],
                cost_units=telemetry["cost_units"],
            )

        return receipt

    @staticmethod
    def _resolve_economy_arm(
        modality_selected: str | None, fallback_to_system2: bool
    ) -> tuple[str, str]:
        """Map a modality tier to (arm_id, harness) for RoutingEconomy telemetry."""
        if modality_selected == ModalityTier.SYSTEM2_LLM.value or (
            modality_selected is None and fallback_to_system2
        ):
            return ("gemini_hydrogen_medium", "gemini")
        return ("local_jev_rule", "local_jev")

    def export_economy_telemetry(
        self, receipt: ModalityRouteReceipt
    ) -> dict[str, Any]:
        """Export structured cost-quality telemetry from a ModalityRouteReceipt."""
        arm_id, harness = self._resolve_economy_arm(
            receipt.modality_selected, receipt.fallback_to_system2
        )
        return {
            "arm_id": arm_id,
            "harness": harness,
            "quality": 1.0 if receipt.success else 0.0,
            "cost_units": float(receipt.cost_units),
            "latency_ms": float(receipt.latency_ms),
            "success": bool(receipt.success),
            "modality_selected": receipt.modality_selected,
            "fallback_to_system2": bool(receipt.fallback_to_system2),
            "receipt_id": receipt.receipt_id,
            "task_id": receipt.task_id,
            "action": receipt.action,
        }
