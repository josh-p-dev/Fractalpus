"""S1 System-1 meta-question router cell for Fractalpus /do."""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from typing import Any

from smartscript_depot.constitution.kernel import check_intelligence_availability

from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

CELL_META: dict[str, Any] = {
    "name": "s1_router_cell",
    "phase": "route",
    "priority": 50,
}

S1_META_QUESTIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "route_action",
        "type": "choice",
        "options": ["ROUTE_TO_EXISTING", "AUTO_COMPOSE_NOW", "PASS_THROUGH"],
        "instructions": (
            "Choose the best routing action for this /do intent: "
            "ROUTE_TO_EXISTING if an existing pack/cell fits cleanly, "
            "AUTO_COMPOSE_NOW if composing a new DAG is tractable and safe, "
            "or PASS_THROUGH to defer to the caller."
        ),
    },
    {
        "id": "existing_fit_confidence",
        "type": "score",
        "instructions": (
            "Rate from 0.0 to 1.0 how confidently an existing pack or cell "
            "satisfies the requested intent without modification."
        ),
    },
    {
        "id": "composition_tractable",
        "type": "noul",
        "instructions": (
            "Is composing a safe, bounded SmartScript DAG for this intent "
            "tractable in a single pass with available primitives?"
        ),
    },
    {
        "id": "authority_fence_clear",
        "type": "noul",
        "instructions": (
            "Is the requested intent clearly within the caller's authority "
            "fence and target scope without destructive escalation?"
        ),
    },
    {
        "id": "non_convergence_risk",
        "type": "noul",
        "instructions": (
            "Is there a high risk that automated routing or composition will "
            "loop, thrash, or fail to converge?"
        ),
    },
    {
        "id": "friction_fuel_worth_harvesting",
        "type": "noul",
        "instructions": (
            "If this intent falls through or encounters friction, is it worth "
            "harvesting as a recurring capability-gap signal?"
        ),
    },
)


def _as_float(value: Any, default: float = 0.0) -> float:
    """Coerce numeric, dict, or string answer shapes into a float in [0.0, 1.0]."""
    if value is None:
        return default
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, Mapping):
        for key in ("score", "value", "probability", "prob", "confidence", "noul"):
            if key in value:
                return _as_float(value[key], default)
        if "answer" in value:
            return _as_float(value["answer"], default)
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "yes", "y", "pass", "ok", "high"}:
            return 1.0
        if text in {"false", "no", "n", "fail", "low"}:
            return 0.0
        try:
            return float(text)
        except ValueError:
            return default
    return default


def _as_choice(value: Any) -> str:
    """Coerce string or dict answer shapes into an uppercase route choice."""
    if isinstance(value, Mapping):
        for key in ("choice", "value", "answer", "selected"):
            if key in value:
                return _as_choice(value[key])
        return ""
    if value is None:
        return ""
    return str(value).strip().upper()


def classify_s1_answers(answers: Mapping[str, Any]) -> dict[str, Any]:
    """Classify the 6 S1 meta-question answers into a deterministic route."""
    route_action = _as_choice(answers.get("route_action"))
    existing_fit = _as_float(answers.get("existing_fit_confidence"), 0.0)
    composition_tractable = _as_float(answers.get("composition_tractable"), 0.0)
    authority_fence_clear = _as_float(answers.get("authority_fence_clear"), 0.0)
    non_convergence_risk = _as_float(answers.get("non_convergence_risk"), 0.0)
    friction_fuel = _as_float(answers.get("friction_fuel_worth_harvesting"), 0.0)

    if authority_fence_clear < 0.50 or non_convergence_risk >= 0.80:
        route = "HOLD"
    elif (
        route_action == "ROUTE_TO_EXISTING"
        and existing_fit >= 0.82
        and authority_fence_clear >= 0.85
        and non_convergence_risk < 0.70
    ):
        route = "ROUTE_TO_EXISTING"
    elif route_action == "AUTO_COMPOSE_NOW" or (
        0.45 <= existing_fit < 0.82 and composition_tractable >= 0.65
    ):
        route = "AUTO_COMPOSE_NOW"
    else:
        route = "PASS_THROUGH"

    return {
        "status": "hold" if route == "HOLD" else "ok",
        "route": route,
        "scores": {
            "route_action": route_action,
            "existing_fit_confidence": existing_fit,
            "composition_tractable": composition_tractable,
            "authority_fence_clear": authority_fence_clear,
            "non_convergence_risk": non_convergence_risk,
            "friction_fuel_worth_harvesting": friction_fuel,
        },
        "friction_fuel_worth_harvesting": friction_fuel >= 0.5,
    }


def get_depot_runtime() -> dict[str, Any]:
    """Dynamically load smartscript_depot runtime primitives and optional algebra."""
    depot_mod = importlib.import_module("smartscript_depot")
    executor_mod = importlib.import_module("smartscript_depot.core.executor")
    registry_mod = importlib.import_module("smartscript_depot.core.registry")
    kernel_mod = importlib.import_module("smartscript_depot.constitution.kernel")

    try:
        algebra_mod: Any = importlib.import_module("smartscript_depot.core.algebra")
        has_algebra = True
    except ImportError:
        algebra_mod = None
        has_algebra = False

    return {
        "version": getattr(depot_mod, "__version__", "unknown"),
        "DagExecutor": executor_mod.DagExecutor,
        "PackRegistry": registry_mod.PackRegistry,
        "ConstitutionKernel": kernel_mod.ConstitutionKernel,
        "has_algebra": has_algebra,
        "algebra": algebra_mod,
    }


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    """Evaluate S1 meta-questions for a do.request.v1 context."""
    state: dict[str, Any] = {
        "request_id": ctx.get("request_id", ""),
        "intent": ctx.get("intent", ""),
        "scope": ctx.get("scope", {}),
        "constraints": ctx.get("constraints", {}),
        "caller": ctx.get("caller", {}),
        "stack_context": ctx.get("stack_context"),
    }

    ask_fn = ctx.get("ask_fn")
    if ask_fn is None:
        availability = check_intelligence_availability(ctx.get("env"))
        if availability == "INTELLIGENCE_UNAVAILABLE":
            return {
                "status": "INTELLIGENCE_UNAVAILABLE",
                "route": "INTELLIGENCE_UNAVAILABLE",
                "reason": "No JEV_API_KEY or OPENROUTER_API_KEY configured",
                "tier": "S1",
                "llm_calls": 0,
            }
        decision = ask_s1_pack(
            state,
            S1_META_QUESTIONS,
            caller_scope="fractalpus.do.s1_router",
        )
        if decision.status != "ok" or decision.answer is None:
            return {
                "status": "INTELLIGENCE_UNAVAILABLE",
                "route": "INTELLIGENCE_UNAVAILABLE",
                "reason": decision.skipped_reason or decision.status,
                "tier": "S1",
                "llm_calls": 0,
            }
        answers: Mapping[str, Any] = decision.answer
        llm_calls = 1
    else:
        raw = ask_fn(state, list(S1_META_QUESTIONS))
        if (
            isinstance(raw, Mapping)
            and "answer" in raw
            and isinstance(raw["answer"], Mapping)
        ):
            answers = raw["answer"]
        elif isinstance(raw, Mapping):
            answers = raw
        else:
            answers = {}
        llm_calls = 0

    result = classify_s1_answers(answers)
    constraints = ctx.get("constraints") or {}
    if (
        result["route"] == "AUTO_COMPOSE_NOW"
        and constraints.get("allow_auto_compose") is False
    ):
        result["route"] = "PASS_THROUGH"
        result["status"] = "ok"
        result["auto_compose_suppressed"] = True

    result["tier"] = "S1"
    result["answers"] = dict(answers)
    result["llm_calls"] = llm_calls
    return result
