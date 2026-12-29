"""S1 System-1 meta-question router cell for Fractalpus /do."""

from __future__ import annotations

import importlib
import os
from collections.abc import Mapping
from typing import Any

from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

try:
    import smartscript_depot as _smartscript_depot

    _DEPOT_VERSION: str | None = getattr(_smartscript_depot, "__version__", None)
except ImportError:
    _smartscript_depot = None
    _DEPOT_VERSION = None

try:
    from smartscript_depot.constitution.kernel import (
        check_intelligence_availability as _depot_check_intelligence_availability,
    )
except ImportError:
    _depot_check_intelligence_availability = None


def check_intelligence_availability(env: Mapping[str, str] | None = None) -> str:
    """Return AVAILABLE when JEV_API_KEY or OPENROUTER_API_KEY is configured."""
    if _depot_check_intelligence_availability is not None:
        return _depot_check_intelligence_availability(env)
    source = os.environ if env is None else env
    jev_key = str(source.get("JEV_API_KEY", "") or "").strip()
    openrouter_key = str(source.get("OPENROUTER_API_KEY", "") or "").strip()
    if not jev_key and not openrouter_key:
        return "INTELLIGENCE_UNAVAILABLE"
    return "AVAILABLE"


try:
    from smartscript_depot.core.algebra import (
        AlgebraicResult,
        Comb,
        ExecContext,
        FanOut,
        Invoke,
        Pipe,
    )

    _HAS_DEPOT_ALGEBRA = True
except ImportError:
    AlgebraicResult = None  # type: ignore[assignment,misc]
    Comb = None  # type: ignore[assignment,misc]
    ExecContext = None  # type: ignore[assignment,misc]
    FanOut = None  # type: ignore[assignment,misc]
    Invoke = None  # type: ignore[assignment,misc]
    Pipe = None  # type: ignore[assignment,misc]
    _HAS_DEPOT_ALGEBRA = False

try:
    from smartscript_depot.core.factory import SmartScriptFactory

    _HAS_DEPOT_FACTORY = True
except ImportError:
    SmartScriptFactory = None  # type: ignore[assignment,misc]
    _HAS_DEPOT_FACTORY = False

try:
    from smartscript_depot.meta.do_router import DoRouter as DepotDoRouter

    _HAS_DEPOT_DO_ROUTER = True
except ImportError:
    DepotDoRouter = None  # type: ignore[assignment,misc]
    _HAS_DEPOT_DO_ROUTER = False

_DEPOT_BACKEND_ACTIVE = _HAS_DEPOT_DO_ROUTER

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


def _normalize_s1_scores(answers: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize the 6 S1 meta-question answers, fail-closed on missing authority fence."""
    return {
        "route_action": _as_choice(answers.get("route_action")),
        "existing_fit_confidence": _as_float(
            answers.get("existing_fit_confidence"), 0.0
        ),
        "composition_tractable": _as_float(
            answers.get("composition_tractable"), 0.0
        ),
        # Fail-closed default: absent authority_fence_clear MUST be 0.0 (HOLD).
        "authority_fence_clear": _as_float(
            answers.get("authority_fence_clear"), 0.0
        ),
        "non_convergence_risk": _as_float(
            answers.get("non_convergence_risk"), 0.0
        ),
        "friction_fuel_worth_harvesting": _as_float(
            answers.get("friction_fuel_worth_harvesting"), 0.0
        ),
    }


def _route_from_scores_stdlib(scores: Mapping[str, Any]) -> str:
    route_action = str(scores["route_action"])
    existing_fit = float(scores["existing_fit_confidence"])
    composition_tractable = float(scores["composition_tractable"])
    authority_fence_clear = float(scores["authority_fence_clear"])
    non_convergence_risk = float(scores["non_convergence_risk"])

    if authority_fence_clear < 0.50 or non_convergence_risk >= 0.80:
        return "HOLD"
    if (
        route_action == "ROUTE_TO_EXISTING"
        and existing_fit >= 0.82
        and authority_fence_clear >= 0.85
        and non_convergence_risk < 0.70
    ):
        return "ROUTE_TO_EXISTING"
    if route_action == "AUTO_COMPOSE_NOW" or (
        0.45 <= existing_fit < 0.82 and composition_tractable >= 0.65
    ):
        return "AUTO_COMPOSE_NOW"
    return "PASS_THROUGH"


def _evaluate_route_with_depot(scores: dict[str, Any]) -> tuple[str, bool]:
    """Delegate routing to DepotDoRouter when available, preserving fail-closed semantics."""
    if DepotDoRouter is None:
        return _route_from_scores_stdlib(scores), False

    decision = DepotDoRouter().evaluate_s1_router(
        intent="",
        candidates=[],
        s1_scores=scores,
    )
    route = str(decision.get("route", "PASS_THROUGH")).upper()
    authority_fence_clear = float(scores["authority_fence_clear"])
    non_convergence_risk = float(scores["non_convergence_risk"])
    if route not in {"HOLD", "ROUTE_TO_EXISTING", "AUTO_COMPOSE_NOW", "PASS_THROUGH"}:
        route = "PASS_THROUGH"
    elif (
        route == "HOLD"
        and authority_fence_clear >= 0.50
        and non_convergence_risk < 0.80
    ):
        route = "PASS_THROUGH"
    return route, True


def _build_s1_classifier_pipeline() -> tuple[Any | None, Any | None]:
    """Pre-compile a lightweight Comb/Pipe/FanOut SmartScript classifier when available."""
    if not (_HAS_DEPOT_ALGEBRA and _HAS_DEPOT_FACTORY):
        return None, None

    def _normalize_step(raw_answers: Mapping[str, Any], _ctx: Any) -> Any:
        return AlgebraicResult(value=_normalize_s1_scores(raw_answers))

    def _safety_step(scores: Mapping[str, Any], _ctx: Any) -> Any:
        auth_ok = float(scores["authority_fence_clear"]) >= 0.50
        conv_ok = float(scores["non_convergence_risk"]) < 0.80
        return AlgebraicResult(
            value={"safe": auth_ok and conv_ok, "scores": dict(scores)}
        )

    def _route_step(scores: Mapping[str, Any], _ctx: Any) -> Any:
        route, depot_active = _evaluate_route_with_depot(dict(scores))
        return AlgebraicResult(
            value={"route": route, "depot_backend_active": depot_active}
        )

    def _merge_step(pair: tuple[dict[str, Any], dict[str, Any]], _ctx: Any) -> Any:
        safety_out, route_out = pair
        scores = safety_out["scores"]
        route = "HOLD" if not safety_out["safe"] else str(route_out["route"])
        depot_active = bool(route_out["depot_backend_active"])
        return AlgebraicResult(
            value={
                "status": "hold" if route == "HOLD" else "ok",
                "route": route,
                "scores": scores,
                "friction_fuel_worth_harvesting": (
                    float(scores["friction_fuel_worth_harvesting"]) >= 0.5
                ),
                "depot_backend_active": depot_active,
                "depot_version": _DEPOT_VERSION,
            }
        )

    normalize_comb = Comb(_normalize_step, op="s1_normalize")
    safety_comb = Comb(_safety_step, op="s1_safety_check")
    route_comb = Comb(_route_step, op="s1_route_eval")
    merge_comb = Comb(_merge_step, op="s1_merge")

    graph = Pipe(Pipe(normalize_comb, FanOut(safety_comb, route_comb)), merge_comb)
    script_cls = SmartScriptFactory.compose(
        "s1_router_classifier",
        graph,
        ability="s1_router",
        version=_DEPOT_VERSION or "0.2.0",
    )
    return graph, script_cls


_S1_CLASSIFIER_GRAPH, _S1_CLASSIFIER_SCRIPT = _build_s1_classifier_pipeline()


def classify_s1_answers(answers: Mapping[str, Any]) -> dict[str, Any]:
    """Classify the 6 S1 meta-question answers into a deterministic route."""
    if _S1_CLASSIFIER_GRAPH is not None and ExecContext is not None:
        algebra_res = _S1_CLASSIFIER_GRAPH(answers, ExecContext())
        if algebra_res.ok and isinstance(algebra_res.value, dict):
            return algebra_res.value

    scores = _normalize_s1_scores(answers)
    route, depot_active = _evaluate_route_with_depot(scores)
    return {
        "status": "hold" if route == "HOLD" else "ok",
        "route": route,
        "scores": scores,
        "friction_fuel_worth_harvesting": (
            float(scores["friction_fuel_worth_harvesting"]) >= 0.5
        ),
        "depot_backend_active": depot_active,
        "depot_version": _DEPOT_VERSION,
    }


def _extract_s1_receipt(decision: Any) -> dict[str, Any]:
    """Extract verifiable receipt fields from a live ask_s1_pack decision."""
    receipt: dict[str, Any] = {}
    for attr in ("call_id", "cost_usd", "latency_ms"):
        val = getattr(decision, attr, None)
        if val is not None:
            receipt[attr] = val
    return receipt


def get_depot_runtime() -> dict[str, Any]:
    """Dynamically load smartscript_depot runtime primitives without crashing on ImportError."""
    depot_available = False
    version: str | None = _DEPOT_VERSION
    try:
        depot_mod = importlib.import_module("smartscript_depot")
        depot_available = True
        version = getattr(depot_mod, "__version__", version)
    except ImportError:
        pass

    try:
        executor_mod = importlib.import_module("smartscript_depot.core.executor")
        dag_executor: Any = getattr(executor_mod, "DagExecutor", None)
    except ImportError:
        dag_executor = None

    try:
        registry_mod = importlib.import_module("smartscript_depot.core.registry")
        pack_registry: Any = getattr(registry_mod, "PackRegistry", None)
    except ImportError:
        pack_registry = None

    try:
        kernel_mod = importlib.import_module("smartscript_depot.constitution.kernel")
        constitution_kernel: Any = getattr(kernel_mod, "ConstitutionKernel", None)
    except ImportError:
        constitution_kernel = None

    try:
        algebra_mod: Any = importlib.import_module("smartscript_depot.core.algebra")
        has_algebra = True
    except ImportError:
        algebra_mod = None
        has_algebra = False

    try:
        factory_mod: Any = importlib.import_module("smartscript_depot.core.factory")
        factory_cls: Any = getattr(factory_mod, "SmartScriptFactory", None)
        has_factory = factory_cls is not None
    except ImportError:
        factory_cls = None
        has_factory = False

    try:
        meta_do_mod: Any = importlib.import_module("smartscript_depot.meta.do_router")
        depot_do_router: Any = getattr(meta_do_mod, "DoRouter", None)
        has_meta_do_router = depot_do_router is not None
    except ImportError:
        depot_do_router = None
        has_meta_do_router = False

    return {
        "depot_available": depot_available,
        "version": version,
        "DagExecutor": dag_executor,
        "PackRegistry": pack_registry,
        "ConstitutionKernel": constitution_kernel,
        "has_algebra": has_algebra,
        "algebra": algebra_mod,
        "has_factory": has_factory,
        "SmartScriptFactory": factory_cls,
        "has_meta_do_router": has_meta_do_router,
        "DepotDoRouter": depot_do_router,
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

    s1_receipt: dict[str, Any] = {}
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
                "depot_backend_active": _DEPOT_BACKEND_ACTIVE,
                "depot_version": _DEPOT_VERSION,
            }
        decision = ask_s1_pack(
            state,
            S1_META_QUESTIONS,
            caller_scope="fractalpus.do.s1_router",
        )
        s1_receipt = _extract_s1_receipt(decision)
        if decision.status != "ok" or decision.answer is None:
            unavailable: dict[str, Any] = {
                "status": "INTELLIGENCE_UNAVAILABLE",
                "route": "INTELLIGENCE_UNAVAILABLE",
                "reason": decision.skipped_reason or decision.status,
                "tier": "S1",
                "llm_calls": 0,
                "depot_backend_active": _DEPOT_BACKEND_ACTIVE,
                "depot_version": _DEPOT_VERSION,
            }
            if s1_receipt:
                unavailable["s1_receipt"] = s1_receipt
                if s1_receipt.get("call_id") is not None:
                    unavailable["call_id"] = s1_receipt["call_id"]
                if s1_receipt.get("cost_usd") is not None:
                    unavailable["cost_usd"] = s1_receipt["cost_usd"]
            return unavailable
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
    result.setdefault("depot_backend_active", _DEPOT_BACKEND_ACTIVE)
    result.setdefault("depot_version", _DEPOT_VERSION)
    if s1_receipt:
        result["s1_receipt"] = s1_receipt
        if s1_receipt.get("call_id") is not None:
            result["call_id"] = s1_receipt["call_id"]
        if s1_receipt.get("cost_usd") is not None:
            result["cost_usd"] = s1_receipt["cost_usd"]
    return result
