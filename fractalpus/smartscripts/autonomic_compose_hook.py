# cli-only-intentional: reason=runtime seam wiring is outside XA-2 (#7357) owned globs expiry=2027-01-31
"""3-Gear autonomic composition hook for SmartScripts (S0 -> S1 Jev -> S2 DeepSeek).

Designed to be called by ``do_router`` / ``pre_invocation`` with:
- ``<10ms`` S0 hot-path target (default ``enable_escalation=False``)
- ``$0`` cost, zero network, zero disk writes, and zero subprocesses on the S0 path
- Optional 3-Gear escalation to S1 (Jev) and S2 (DeepSeek) when S0 misses and
  ``enable_escalation=True`` (or ``FRACTALPUS_COMPOSE_HOOK_3GEAR`` is truthy)
- Dependency-injectable ``s1_escalator`` / ``s2_escalator`` callbacks for live
  or offline unit-test wiring
- Strictly fail-open error handling with honest provenance (no fake fallbacks)
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.port_graph import (
    PackPortNode,
    find_composition_paths,
    load_port_catalog,
)

EscalatorFn = Callable[[str, Sequence[PackPortNode], int], dict[str, Any] | None]

__all__ = ["EscalatorFn", "resolve_escalation_models", "suggest_composition"]

_THREE_GEAR_ENV_VAR = "FRACTALPUS_COMPOSE_HOOK_3GEAR"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})

_MULTI_STEP_MARKERS: tuple[str, ...] = (
    " and ",
    " then ",
    " -> ",
    ", ",
    " plus ",
    " into ",
)


def _has_multi_step_signal(text: str) -> bool:
    """Return ``True`` when *text* contains a multi-step conjunction marker."""
    lowered = text.lower()
    if any(marker in lowered for marker in _MULTI_STEP_MARKERS):
        return True
    return "->" in lowered


def _is_too_short_single_token(cleaned: str) -> bool:
    """Fast-reject empty or single-word non-composable chatter."""
    if not cleaned:
        return True
    if "->" in cleaned or "," in cleaned:
        return False
    return len(cleaned.split()) < 2


def _is_three_gear_enabled(enable_escalation: bool) -> bool:
    """Return ``True`` when optional S1/S2 escalation is explicitly enabled."""
    if enable_escalation:
        return True
    raw = os.environ.get(_THREE_GEAR_ENV_VAR, "").strip().lower()
    return raw in _TRUTHY_ENV_VALUES


def resolve_escalation_models() -> dict[str, str]:
    """Resolve S1 (Jev) and S2 (DeepSeek) model IDs dynamically via ``config_loader``."""
    s1_model = ""
    s2_model = ""
    try:
        from scripts import config_loader

        s1_model = str(getattr(config_loader, "MODEL_SLUG_JEV_1_16_0", "")).strip()
        cfg = config_loader.load_config() if hasattr(config_loader, "load_config") else {}
        if isinstance(cfg, dict):
            jev_cfg = cfg.get("jev")
            if isinstance(jev_cfg, dict) and isinstance(jev_cfg.get("model"), str):
                candidate = jev_cfg["model"].strip()
                if candidate:
                    s1_model = candidate
            openrouter_cfg = cfg.get("openrouter")
            if isinstance(openrouter_cfg, dict):
                for key in ("planner_model", "s2_model", "model", "default_model"):
                    val = openrouter_cfg.get(key)
                    if isinstance(val, str) and val.strip():
                        s2_model = val.strip()
                        break
            if not s2_model:
                models_cfg = cfg.get("models")
                if isinstance(models_cfg, dict):
                    for key in ("s2", "planner"):
                        val = models_cfg.get(key)
                        if isinstance(val, str) and val.strip():
                            s2_model = val.strip()
                            break
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        return {"s1": s1_model, "s2": s2_model}
    return {"s1": s1_model, "s2": s2_model}


def _validate_escalated_plan(
    plan: Any,
    *,
    intent: str,
    tier: str,
    min_steps: int,
    escalation_reason: str,
    escalation_attempted: list[str],
    elapsed_ms: float,
    model_used: str = "",
) -> dict[str, Any] | None:
    """Validate and normalize an S1/S2 escalated composition dict."""
    if not isinstance(plan, dict):
        return None
    raw_pack_ids = plan.get("pack_ids")
    if isinstance(raw_pack_ids, (str, bytes)) or not isinstance(raw_pack_ids, Sequence):
        return None
    pack_ids = [pid.strip() for pid in raw_pack_ids if isinstance(pid, str) and pid.strip()]
    if len(pack_ids) != len(raw_pack_ids) or len(pack_ids) < min_steps:
        return None
    if not math.isfinite(elapsed_ms):
        return None

    normalized = dict(plan)
    normalized.setdefault("matched", True)
    normalized["intent"] = intent
    normalized["pack_ids"] = pack_ids
    normalized["tier_used"] = tier
    normalized["escalation_reason"] = escalation_reason
    normalized["escalation_attempted"] = list(escalation_attempted)
    normalized["solve_ms"] = elapsed_ms
    if model_used:
        normalized.setdefault("model_used", model_used)
    return normalized


def _run_s0(
    intent: str,
    cleaned: str,
    resolved_catalog: list[PackPortNode],
    *,
    min_steps: int,
    repo_root: str | Path,
    started: float,
) -> dict[str, Any] | None:
    """Attempt the fast, $0, zero-network S0 port-graph match."""
    from fractalpus.smartscripts.auto_composer import infer_goal_ports

    raw_goals, available_inputs = infer_goal_ports(
        cleaned,
        resolved_catalog,
        repo_root=repo_root,
    )
    goals = [str(g).strip() for g in raw_goals if str(g).strip()]
    if not goals:
        return None

    distinct_goals = {g.lower() for g in goals}
    if not _has_multi_step_signal(cleaned) and len(distinct_goals) < 2:
        return None

    plans = find_composition_paths(
        goals,
        available_inputs=available_inputs,
        catalog=resolved_catalog,
    )
    if not plans:
        return None

    best = plans[0]
    if len(best.nodes) < min_steps:
        return None

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
    est_cost = float(best.estimated_cost_usd)
    est_latency = float(best.estimated_latency_ms)
    if not (
        math.isfinite(elapsed_ms)
        and math.isfinite(est_cost)
        and math.isfinite(est_latency)
    ):
        return None

    pack_ids = [n.pack_id for n in best.nodes]
    if any(not isinstance(pid, str) or not pid.strip() for pid in pack_ids):
        return None
    chain = " -> ".join(pack_ids)
    summary = f"Composable {len(pack_ids)}-step SmartScript ({best.strategy}): {chain}"

    return {
        "matched": True,
        "intent": intent,
        "summary": summary,
        "command": best.to_cli_command(intent),
        "pack_ids": pack_ids,
        "edges": [e.to_dict() for e in best.edges],
        "layers": [list(layer) for layer in best.layers],
        "estimated_cost_usd": est_cost,
        "estimated_latency_ms": est_latency,
        "solve_ms": elapsed_ms,
        "tier_used": "s0",
        "escalation_reason": None,
        "escalation_attempted": [],
    }


def _try_escalate(
    cleaned: str,
    intent: str,
    resolved_catalog: list[PackPortNode],
    *,
    min_steps: int,
    started: float,
    s1_escalator: EscalatorFn | None,
    s2_escalator: EscalatorFn | None,
) -> dict[str, Any] | None:
    """Run optional S1 (Jev) -> S2 (DeepSeek) fail-open escalation after an S0 miss."""
    models = resolve_escalation_models()
    attempted: list[str] = []

    if s1_escalator is not None:
        attempted.append("s1")
        try:
            s1_raw = s1_escalator(cleaned, resolved_catalog, min_steps)
        except Exception:  # noqa: BLE001 - fail-open hook around injected S1 callback
            s1_raw = None
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        validated = _validate_escalated_plan(
            s1_raw,
            intent=intent,
            tier="s1",
            min_steps=min_steps,
            escalation_reason="s0_miss",
            escalation_attempted=attempted,
            elapsed_ms=elapsed_ms,
            model_used=models.get("s1", ""),
        )
        if validated is not None:
            return validated

    if s2_escalator is not None:
        attempted.append("s2")
        reason = "s1_miss_or_error" if "s1" in attempted else "s0_miss"
        try:
            s2_raw = s2_escalator(cleaned, resolved_catalog, min_steps)
        except Exception:  # noqa: BLE001 - fail-open hook around injected S2 callback
            s2_raw = None
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        validated = _validate_escalated_plan(
            s2_raw,
            intent=intent,
            tier="s2",
            min_steps=min_steps,
            escalation_reason=reason,
            escalation_attempted=attempted,
            elapsed_ms=elapsed_ms,
            model_used=models.get("s2", ""),
        )
        if validated is not None:
            return validated

    return None


def suggest_composition(
    intent: str,
    *,
    catalog: Sequence[PackPortNode] | None = None,
    min_steps: int = 2,
    repo_root: str | Path = ".",
    enable_escalation: bool = False,
    s1_escalator: EscalatorFn | None = None,
    s2_escalator: EscalatorFn | None = None,
) -> dict[str, Any] | None:
    """Suggest a composed multi-step SmartScript plan for *intent*.

    Runs the fast, ``$0``, zero-network S0 port-graph matcher first.
    When S0 misses and ``enable_escalation=True`` (or
    ``FRACTALPUS_COMPOSE_HOOK_3GEAR`` is truthy), optionally escalates through
    ``s1_escalator`` (Jev) and then ``s2_escalator`` (DeepSeek).

    Returns a structured suggestion dict with ``tier_used`` provenance when a
    valid composition with at least ``min_steps`` nodes is found, or ``None``
    for non-composable chatter, misses, or unexpected errors (fail-open).
    """
    try:
        if not isinstance(intent, str):
            return None
        if isinstance(min_steps, bool) or not isinstance(min_steps, int) or min_steps < 1:
            return None
        if catalog is not None and (
            isinstance(catalog, (str, bytes)) or not isinstance(catalog, Sequence)
        ):
            return None
        if not isinstance(repo_root, (str, Path)):
            return None

        cleaned = intent.strip()
        if _is_too_short_single_token(cleaned):
            return None

        started = time.perf_counter()
        resolved_catalog = list(catalog) if catalog is not None else load_port_catalog()

        s0_result = _run_s0(
            intent,
            cleaned,
            resolved_catalog,
            min_steps=min_steps,
            repo_root=repo_root,
            started=started,
        )
        if s0_result is not None:
            return s0_result

        if not _is_three_gear_enabled(enable_escalation):
            return None

        return _try_escalate(
            cleaned,
            intent,
            resolved_catalog,
            min_steps=min_steps,
            started=started,
            s1_escalator=s1_escalator,
            s2_escalator=s2_escalator,
        )
    except Exception:  # noqa: BLE001 - fail-open hook so callers never crash
        return None
