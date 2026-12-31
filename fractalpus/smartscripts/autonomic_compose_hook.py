# cli-only-intentional: reason=runtime seam wiring is outside SD-1 (#6392) owned globs expiry=2027-01-31
"""Lightweight S0-only autonomic composition hook for SmartScripts.

Designed to be called by ``do_router`` / ``pre_invocation`` with:
- ``<10ms`` hot-path target
- ``$0`` cost (no Jev, no OpenRouter, no LLM calls)
- Zero network, zero disk writes, zero subprocesses
- Fail-open error handling so hook callers never crash
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.port_graph import (
    PackPortNode,
    find_composition_paths,
    load_port_catalog,
)

__all__ = ["suggest_composition"]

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
    if "->" in lowered:
        return True
    return False


def _is_too_short_single_token(cleaned: str) -> bool:
    """Fast-reject empty or single-word non-composable chatter."""
    if not cleaned:
        return True
    if "->" in cleaned or "," in cleaned:
        return False
    return len(cleaned.split()) < 2


def _read_auto_activate_state(repo_root: str | Path) -> bool | None:
    """Read ``smartscripts.auto_activate`` from ``<repo_root>/.ops/fractalpus.json``.

    Pure stdlib, fail-open, zero subprocesses, zero network, zero disk writes.
    Returns ``bool`` when explicitly configured as a boolean, else ``None``.
    """
    try:
        cfg_path = Path(repo_root) / ".ops" / "fractalpus.json"
        if not cfg_path.is_file():
            return None
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        smartscripts = data.get("smartscripts")
        if not isinstance(smartscripts, dict):
            return None
        value = smartscripts.get("auto_activate")
        return value if isinstance(value, bool) else None
    except Exception:
        return None


def suggest_composition(
    intent: str,
    *,
    catalog: Sequence[PackPortNode] | None = None,
    min_steps: int = 2,
    repo_root: str | Path = ".",
) -> dict[str, Any] | None:
    """Suggest an S0-composed multi-step SmartScript plan for *intent*.

    Returns a structured suggestion dict when a valid composition with at least
    ``min_steps`` nodes is found, or ``None`` for non-composable chatter,
    insufficient steps, or any unexpected error (fail-open).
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

        auto_activate = _read_auto_activate_state(repo_root)
        if auto_activate is False:
            return None

        started = time.perf_counter()

        # Lazy import keeps module import overhead minimal and fails open cleanly.
        from fractalpus.smartscripts.auto_composer import infer_goal_ports

        resolved_catalog = list(catalog) if catalog is not None else load_port_catalog()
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
            "auto_activate": auto_activate,
            "provenance": "suggestion_only",
            "savings_estimated": True,
        }
    except Exception:
        return None
