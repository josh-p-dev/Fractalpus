"""Hosted-Jev drift fallback hook cell for SmartScript v2 compilation.

Builds per-step fallback hooks targeting hosted ``jev-1.16.0`` and provides
``dispatch_jev_fallback`` to propose selector re-grounding heals with full
cost and provenance telemetry receipts.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.trajectory_cells.base import (
    CellContext,
    TrajectoryCell,
    register_trajectory_cell,
)
from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack, propose_drift_heal

_SELECTOR_KEYS: tuple[str, ...] = ("recovered_selector", "selector", "reanchor_selector")


@dataclass
class FallbackHookSpec:
    """Declarative hosted-Jev fallback hook attached to a compiled step."""

    node_id: str
    trigger: str = "selector_or_ui_drift"
    provider: str = "hosted_jev_1.16.0"
    endpoint: str = HOSTED_JEV_ENDPOINT
    model_id: str = HOSTED_JEV_MODEL_ID
    execution_kind: str = "hosted_api"
    reground_selector: bool = True
    original_selector: str = ""
    modality: str = "dom"

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "trigger": self.trigger,
            "provider": self.provider,
            "endpoint": self.endpoint,
            "model_id": self.model_id,
            "execution_kind": self.execution_kind,
            "reground_selector": bool(self.reground_selector),
            "original_selector": self.original_selector,
            "modality": self.modality,
        }


@dataclass
class FallbackTelemetryReceipt:
    """Honest hosted-Jev fallback execution receipt."""

    node_id: str
    step_index: int
    fallback_triggered: bool = True
    execution_kind: str = "hosted_api"
    provider: str = "hosted_jev_1.16.0"
    model_id: str = HOSTED_JEV_MODEL_ID
    endpoint: str = HOSTED_JEV_ENDPOINT
    drift_kind: str = ""
    drift_reason: str = ""
    recovered: bool = False
    original_selector: str = ""
    recovered_selector: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float = 0.0
    latency_ms: float | None = None
    call_id: str | None = None
    tri_state: str = "escalate"
    status: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "step_index": int(self.step_index),
            "fallback_triggered": True,
            "execution_kind": "hosted_api",
            "provider": "hosted_jev_1.16.0",
            "model_id": HOSTED_JEV_MODEL_ID,
            "endpoint": self.endpoint,
            "drift_kind": self.drift_kind,
            "drift_reason": self.drift_reason,
            "recovered": bool(self.recovered),
            "original_selector": self.original_selector,
            "recovered_selector": self.recovered_selector,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": float(self.cost_usd),
            "latency_ms": self.latency_ms,
            "call_id": self.call_id,
            "tri_state": self.tri_state,
            "status": self.status,
        }


def _extract_selector_from_mapping(data: Any) -> str:
    if not isinstance(data, Mapping):
        return ""
    for key in _SELECTOR_KEYS:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("answers", "answer"):
        nested = data.get(nested_key)
        if isinstance(nested, Mapping):
            found = _extract_selector_from_mapping(nested)
            if found:
                return found
    return ""


def _extract_strategy(data: Any) -> str:
    if not isinstance(data, Mapping):
        return ""
    val = data.get("heal_strategy")
    if isinstance(val, str):
        return val.strip().lower()
    if isinstance(val, Mapping):
        choice = val.get("choice") or val.get("value")
        if isinstance(choice, str):
            return choice.strip().lower()
    for nested_key in ("answers", "answer"):
        nested = data.get(nested_key)
        if isinstance(nested, Mapping):
            found = _extract_strategy(nested)
            if found:
                return found
    return ""


def build_fallback_hooks(steps: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Build hosted-Jev fallback hook specifications keyed by ``node_id``."""
    hooks: dict[str, dict[str, Any]] = {}
    for idx, step in enumerate(steps):
        step_index = int(step.get("index", idx))
        node_id = str(step.get("node_id") or f"step_{step_index}")
        selector = str(step.get("selector") or "")
        if not selector and isinstance(step.get("target"), Mapping):
            selector = str(step["target"].get("selector") or "")
        modality = str(step.get("modality") or "dom")
        spec = FallbackHookSpec(
            node_id=node_id,
            original_selector=selector,
            modality=modality,
        )
        hooks[node_id] = spec.to_dict()
    return hooks


def dispatch_jev_fallback(
    step_spec: Mapping[str, Any],
    *,
    drift_kind: str = "selector_drift",
    drift_reason: str = "selector_not_found",
    payload: Mapping[str, Any] | None = None,
    ask_pack_fn: Callable[..., Any] | None = None,
    model: str = HOSTED_JEV_MODEL_ID,
    budget_ledger: Any = None,
) -> tuple[dict[str, Any], FallbackTelemetryReceipt]:
    """Dispatch a hosted-Jev drift-heal fallback and return updated step + receipt."""
    updated_step = copy.deepcopy(dict(step_spec))
    step_index = int(updated_step.get("index", 0))
    node_id = str(updated_step.get("node_id") or f"step_{step_index}")
    original_selector = str(updated_step.get("selector") or "")
    modality = str(updated_step.get("modality") or "dom")

    heal_result = propose_drift_heal(
        dict(payload) if payload is not None else {"step": updated_step},
        modality=modality,
        step_index=step_index,
        drift_kind=drift_kind,
        drift_reason=drift_reason,
        ask_pack_fn=ask_pack_fn,
        model=model,
        budget_ledger=budget_ledger,
    )

    input_tokens = heal_result.get("input_tokens")
    output_tokens = heal_result.get("output_tokens")
    cost_usd = max(float(estimate_hosted_jev_cost_usd(input_tokens, output_tokens) or 0.0), 0.0)

    anchor_patch = heal_result.get("anchor_patch")
    recovered_selector = _extract_selector_from_mapping(anchor_patch)
    strategy = _extract_strategy(anchor_patch)
    resolved = bool(heal_result.get("resolved"))
    recovered = bool(resolved and (recovered_selector or strategy == "reanchor"))

    if recovered and recovered_selector:
        updated_step["selector"] = recovered_selector
        updated_step["regrounded"] = True
    elif recovered:
        updated_step["regrounded"] = True

    receipt = FallbackTelemetryReceipt(
        node_id=node_id,
        step_index=step_index,
        fallback_triggered=True,
        execution_kind="hosted_api",
        provider="hosted_jev_1.16.0",
        model_id=HOSTED_JEV_MODEL_ID,
        endpoint=HOSTED_JEV_ENDPOINT,
        drift_kind=drift_kind,
        drift_reason=drift_reason,
        recovered=recovered,
        original_selector=original_selector,
        recovered_selector=recovered_selector,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        latency_ms=heal_result.get("latency_ms"),
        call_id=heal_result.get("call_id"),
        tri_state=str(heal_result.get("tri_state") or "escalate"),
        status=str(heal_result.get("status") or "ok"),
    )
    return updated_step, receipt


@register_trajectory_cell
class JevFallbackHookCell(TrajectoryCell):
    """Drop-in cell that populates ``context.fallback_hooks``."""

    cell_id = "jev_fallback_hook"
    stage = "fallback_hooks"
    priority = 30

    def apply(self, context: CellContext) -> CellContext:
        context.fallback_hooks = build_fallback_hooks(context.steps)
        return context


__all__ = [
    "FallbackHookSpec",
    "FallbackTelemetryReceipt",
    "JevFallbackHookCell",
    "ask_s1_pack",
    "build_fallback_hooks",
    "dispatch_jev_fallback",
]
