"""Task- and cost-aware OpenRouter 59-provider auto-router.

Pure Python 3.10+ stdlib. Selects the optimal OpenRouter provider routing
policy and reasoning configuration for ``deepseek/deepseek-v4.1-flash-1214``
based on task kind, latency budget, reasoning requirement, and privacy mode.
"""

from __future__ import annotations

import json
import math
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

__all__ = [
    "EU_OPENROUTER_BASE_URL",
    "OPENROUTER_BASE_URL",
    "RECOMMENDED_MODEL",
    "VALID_ROUTING_MODES",
    "fetch_endpoints_snapshot",
    "normalize_budget_policy",
    "select_provider_route",
    "why_recommended_deepseek_v41_1214",
]

RECOMMENDED_MODEL = "deepseek/deepseek-v4.1-flash-1214"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
EU_OPENROUTER_BASE_URL = "https://eu.openrouter.ai/api/v1"

VALID_ROUTING_MODES: tuple[str, ...] = (
    "floor",
    "balanced",
    "nitro",
    "deep_reasoning",
    "privacy_strict",
    "eu_in_region",
)

_FLOOR_TASKS = frozenset({
    "bulk_logs",
    "sleep_consolidation",
    "trace_mining",
    "batch_summarize",
})
_NITRO_TASKS = frozenset({
    "interactive_hook",
    "pre_tool_use",
    "live_triage",
})
_DEEP_REASONING_TASKS = frozenset({
    "auto_composer",
    "decision_compiler",
    "root_cause_forensics",
})
_HYPER_SQUAD_TASKS = frozenset({
    "hyper_squad",
    "sovereign_sweep",
    "high_throughput",
})
_UNCAPPED_BUDGET_TOKENS = frozenset({
    "",
    "unlimited",
    "none",
    "null",
    "uncapped",
    "inf",
    "infinity",
})

_ENDPOINTS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def normalize_budget_policy(
    daily_budget_usd: float | str | None = None,
) -> dict[str, Any]:
    """Normalize an optional daily USD budget into a canonical policy dict.

    ``None`` and case-insensitive uncapped tokens (``""``, ``"unlimited"``,
    ``"none"``, ``"null"``, ``"uncapped"``, ``"inf"``, ``"infinity"``) return
    an uncapped policy. Positive finite numeric values (or numeric strings)
    return a capped policy. Booleans, non-positive values, ``NaN``, numeric
    ``Inf``, and invalid strings/types raise ``ValueError``.
    """
    if daily_budget_usd is None:
        return {"daily_budget_usd": None, "uncapped": True, "mode": "unlimited"}

    if isinstance(daily_budget_usd, bool):
        raise ValueError(
            "daily_budget_usd must be a positive finite number or uncapped token, not bool."
        )

    if isinstance(daily_budget_usd, str):
        cleaned = daily_budget_usd.strip().lower()
        if cleaned in _UNCAPPED_BUDGET_TOKENS:
            return {"daily_budget_usd": None, "uncapped": True, "mode": "unlimited"}
        try:
            value = float(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"Invalid daily_budget_usd string: {daily_budget_usd!r}"
            ) from exc
    elif isinstance(daily_budget_usd, (int, float)):
        try:
            value = float(daily_budget_usd)
        except OverflowError as exc:
            raise ValueError(
                f"Invalid daily_budget_usd value: {daily_budget_usd!r}"
            ) from exc
    else:
        raise ValueError(
            f"Unsupported daily_budget_usd type: {type(daily_budget_usd).__name__}"
        )

    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(
            f"daily_budget_usd must be a positive finite number, got {daily_budget_usd!r}."
        )

    return {"daily_budget_usd": value, "uncapped": False, "mode": "capped"}


def select_provider_route(
    *,
    task_kind: str = "general",
    token_estimate: int = 0,
    latency_budget_ms: int | None = None,
    needs_reasoning: bool = False,
    privacy_mode: str = "standard",
    model: str = RECOMMENDED_MODEL,
    daily_budget_usd: float | str | None = None,
    auto_provider_routing: bool = True,
) -> dict[str, Any]:
    """Select the optimal OpenRouter provider routing configuration.

    Modes:
    - ``privacy_strict`` / ``eu_in_region``: fail-closed zero-data-retention
      (``data_collection="deny"``), plus ``https://eu.openrouter.ai/api/v1``
      when ``privacy_mode == "eu_in_region"``.
    - ``deep_reasoning``: ``auto_composer``, ``decision_compiler``,
      ``root_cause_forensics``, or ``needs_reasoning=True`` -> high reasoning
      effort with parameter enforcement.
    - ``nitro``: ``hyper_squad``, ``sovereign_sweep``, ``high_throughput``
      (no ``max_price`` throttling so all 59+ healthy OpenRouter providers stay
      eligible), plus ``interactive_hook``, ``pre_tool_use``, ``live_triage``, or
      ``latency_budget_ms <= 600`` -> throughput-sorted low-TTFT routing.
    - ``floor``: ``bulk_logs``, ``sleep_consolidation``, ``trace_mining``,
      ``batch_summarize`` -> price-sorted with strict ``max_price`` guard.
    - ``balanced`` (default): ``humanizer``, ``dialogue``, ``gh_portal``,
      ``context_membrane``, ``smartscript_json``, etc. -> high-uptime balanced
      routing that blocks ``$0.90/$3.65`` Ultrafast price spikes.
    """
    budget_policy = normalize_budget_policy(daily_budget_usd)
    auto_routing = bool(auto_provider_routing)
    norm_task = str(task_kind or "general").strip().lower()
    norm_privacy = str(privacy_mode or "standard").strip().lower()
    base_url = OPENROUTER_BASE_URL

    if norm_privacy in ("privacy_strict", "eu_in_region"):
        mode = norm_privacy
        if norm_privacy == "eu_in_region":
            base_url = EU_OPENROUTER_BASE_URL
        provider: dict[str, Any] = {
            "data_collection": "deny",
            "allow_fallbacks": auto_routing,
        }
        reasoning: dict[str, Any] = {
            "effort": "high" if needs_reasoning else "none",
        }
        rationale = (
            "Fail-closed EU in-region zero-data-retention routing via eu.openrouter.ai."
            if norm_privacy == "eu_in_region"
            else "Strict privacy routing with data_collection='deny' and automatic fallbacks."
        )
    elif needs_reasoning or norm_task in _DEEP_REASONING_TASKS:
        mode = "deep_reasoning"
        provider = {
            "require_parameters": True,
            "allow_fallbacks": auto_routing,
        }
        reasoning = {"effort": "high"}
        rationale = (
            "Deep reasoning mode with effort='high' and require_parameters=True "
            "for complex synthesis, decision compilation, or root-cause forensics."
        )
    elif norm_task in _HYPER_SQUAD_TASKS:
        mode = "nitro"
        provider = {
            "sort": "throughput",
            "allow_fallbacks": auto_routing,
        }
        reasoning = {"effort": "none"}
        rationale = (
            "Hyper-squad throughput-sorted nitro mode with no max_price throttling "
            "so all 59+ healthy OpenRouter providers stay eligible."
        )
    elif norm_task in _NITRO_TASKS or (
        latency_budget_ms is not None and int(latency_budget_ms) <= 600
    ):
        mode = "nitro"
        provider = {
            "sort": "throughput",
            "allow_fallbacks": auto_routing,
        }
        reasoning = {"effort": "none"}
        rationale = (
            "Low-latency nitro mode (0.19-0.27s TTFT, 222-808 tok/s) sorted by "
            "throughput for interactive hooks and live triage."
        )
    elif norm_task in _FLOOR_TASKS:
        mode = "floor"
        provider = {
            "sort": "price",
            "allow_fallbacks": auto_routing,
            "max_price": {"prompt": 0.05, "completion": 0.30},
        }
        reasoning = {"effort": "none"}
        rationale = (
            "Lowest-cost floor mode targeting KV-cache winners (Fireworks SpotFlex, "
            "ModelRun, Pareto Inference, PrimaLabs, Cloudflare) with max_price guard."
        )
    else:
        mode = "balanced"
        provider = {
            "allow_fallbacks": auto_routing,
            "require_parameters": True,
            "max_price": {"prompt": 0.16, "completion": 0.65},
        }
        reasoning = {"effort": "none"}
        rationale = (
            "Balanced default mode targeting 183-215 tok/s, 0.38-0.50s latency, and "
            "100% uptime while blocking $0.90/$3.65 Ultrafast price spikes."
        )

    return {
        "mode": mode,
        "model": model,
        "task_kind": norm_task,
        "token_estimate": max(0, int(token_estimate)),
        "latency_budget_ms": latency_budget_ms,
        "privacy_mode": norm_privacy,
        "base_url": base_url,
        "provider": provider,
        "reasoning": reasoning,
        "rationale": rationale,
        "daily_budget_usd": budget_policy["daily_budget_usd"],
        "uncapped": budget_policy["uncapped"],
        "budget_mode": budget_policy["mode"],
        "auto_provider_routing": auto_routing,
    }


def why_recommended_deepseek_v41_1214() -> dict[str, Any]:
    """Return structured + human-readable rationale for the recommended default."""
    return {
        "recommended_model": RECOMMENDED_MODEL,
        "companion_s1_model": "jev-1.16.0",
        "headline": (
            "deepseek/deepseek-v4.1-flash-1214 is our recommended default for downstream "
            "Fractalpus repos: frontier agentic quality at ~$0.00677/1M effective cached "
            "input across 59+ auto-routed OpenRouter endpoints (99.94% availability)."
        ),
        "pricing": {
            "listed_input_per_1m_usd": 0.02,
            "listed_output_per_1m_usd": 0.10,
            "effective_cached_input_per_1m_usd": 0.00677,
            "kv_cache_hit_rate_note": "95%+ KV-cache hits on repetitive agent/repo prefixes",
            "jev_s1_promo": "$0.021/1M input promo through 2026-12-31 UTC, $0 output",
        },
        "reliability": {
            "three_day_uptime_pct": 100.0,
            "routed_availability_pct": 99.94,
            "unrouted_availability_pct": 98.94,
            "endpoint_count": 59,
        },
        "architecture": {
            "release": "Dec 14, 2026 CED sparse MoE update",
            "context_window_tokens": 1_000_000,
            "parallel_tool_calling": True,
            "completion_speed_note": "Shorter completion times than Flash 1017",
        },
        "benchmarks": {
            "automation_bench_aa": "75.8% (#13/68)",
            "terminal_bench_4_1": "55.6% (#20/166)",
            "coding_agent_index": "49.0",
            "intelligence_index": "40.0 (#16/46)",
        },
        "summary_bullets": [
            "Dec 14, 2026 CED sparse MoE update with 1.0M context, parallel tool calling, and shorter completion times than Flash 1017.",
            "$0.02/1M input & $0.10/1M output listed — drops to ~$0.00677/1M weighted-average effective input with 95%+ KV-cache hits.",
            "100.00% 3-day uptime and 99.94% availability across 59+ OpenRouter endpoints (vs 98.94% without auto-routing).",
            "Top-tier agentic benchmarks: 75.8% AutomationBench-AA (#13/68), 55.6% Terminal-Bench 4.1 (#20/166), 49.0 Coding Agent Index, 40.0 Intelligence Index (#16/46).",
            "Pairs seamlessly with hosted jev-1.16.0 ($0.021/1M promo thru 2026-12-31 UTC, $0 output) for sub-second System-1 reflex gates.",
        ],
    }


def fetch_endpoints_snapshot(
    model: str = RECOMMENDED_MODEL,
    *,
    timeout_s: float = 8.0,
    base_url: str = OPENROUTER_BASE_URL,
    cache_ttl_s: float = 300.0,
) -> dict[str, Any]:
    """Fetch public OpenRouter Endpoints metadata (zero API key required).

    Uses an in-process TTL cache and returns a clean offline fallback dict on
    network or HTTP errors.
    """
    cache_key = f"{base_url.rstrip('/')}|{model}"
    now = time.monotonic()
    cached = _ENDPOINTS_CACHE.get(cache_key)
    if cached is not None and (now - cached[0]) < cache_ttl_s:
        return dict(cached[1])

    encoded_model = urllib.parse.quote(model, safe="/")
    url = f"{base_url.rstrip('/')}/models/{encoded_model}/endpoints"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "fractalpus-provider-router/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
        endpoints = []
        if isinstance(data, dict):
            inner = data.get("data")
            if isinstance(inner, dict) and isinstance(inner.get("endpoints"), list):
                endpoints = inner["endpoints"]
            elif isinstance(data.get("endpoints"), list):
                endpoints = data["endpoints"]
        result = {
            "ok": True,
            "offline_fallback": False,
            "model": model,
            "endpoint_count": len(endpoints),
            "endpoints": endpoints,
            "error": None,
        }
        _ENDPOINTS_CACHE[cache_key] = (now, result)
        return dict(result)
    except Exception as exc:
        return {
            "ok": False,
            "offline_fallback": True,
            "model": model,
            "endpoint_count": 0,
            "endpoints": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
