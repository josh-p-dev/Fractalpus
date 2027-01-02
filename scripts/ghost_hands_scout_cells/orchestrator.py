"""Top-level scout orchestration: scout_sources_hyper_parallel and scout_urls."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .bridges import try_load_web_swarm_orchestrator
from .cache import compute_cache_key, read_cache, write_cache
from .constants import (
    _VALID_HYPER_MODES,
    DEFAULT_CACHE_TTL_S,
    DEFAULT_FARM_WALL_CLOCK_S,
    DEFAULT_MAX_PER_DOMAIN,
    DEFAULT_PER_TAB_TIMEOUT_S,
    MAX_CONCURRENCY_PER_HOST,
    STATUS_BLOCKED,
    STATUS_ERROR,
    STATUS_HUMAN_HANDOFF_REQUIRED,
    STATUS_OK,
    STATUS_TIMEOUT,
)
from .hyper_runner import _run_hyper_parallel_async
from .resources import resolve_effective_concurrency
from .transport import (
    MockScoutCDPTransport,
    _scout_urls_live,
    _scout_urls_mock,
    _websockets_available,
    find_browser_binary,
)


def scout_sources_hyper_parallel(
    urls: Sequence[str],
    *,
    query: str = "",
    mode: str = "auto",
    max_concurrency: int | None = None,
    max_per_domain: int | None = DEFAULT_MAX_PER_DOMAIN,
    min_host_interval_ms: float = 0.0,
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    mock_transport: MockScoutCDPTransport | None = None,
    http_fetcher: Callable[..., Mapping[str, Any]] | None = None,
    web_swarm_orchestrator: Any | None = None,
    browser_path: str = "",
    cache_dir: str | Path | None = None,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    no_cache: bool = False,
    measure_serial: bool = False,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scout sources concurrently with live OS RAM/CPU admission, domain politeness, and Ghost Hands bridge."""
    del query  # Reserved for downstream query-aware scoring/routing alignment.
    url_list = [str(u) for u in urls]
    if mode not in _VALID_HYPER_MODES:
        raise ValueError(f"Unsupported mode {mode!r}; expected one of {sorted(_VALID_HYPER_MODES)}")

    requested_concurrency: int | None = (
        max(1, int(max_concurrency)) if max_concurrency is not None else None
    )
    resolved_admission = resolve_effective_concurrency(
        requested_concurrency,
        source_count=len(url_list) or None,
        resource_probe=resource_probe,
        mode=mode,
    )
    effective_concurrency = int(resolved_admission["effective_concurrency"])
    effective_max_per_domain: int | None = (
        max(1, int(max_per_domain)) if max_per_domain is not None else None
    )
    resolved_browser = find_browser_binary(browser_path)
    ws_ok = _websockets_available()

    bridge_fallback_reason: str | None = None
    web_swarm_mod: Any | None = None

    if mode == "ghost_hands" or (mode == "auto" and web_swarm_orchestrator is not None):
        web_swarm_mod, mod_reason = try_load_web_swarm_orchestrator()
        if web_swarm_orchestrator is not None or web_swarm_mod is not None:
            bridge_used = "web_swarm"
            effective_mode = "ghost_hands"
        else:
            bridge_fallback_reason = mod_reason
            if mock_transport is not None:
                bridge_used = "mock_cdp"
                effective_mode = "mock"
            else:
                bridge_used = "static_http"
                effective_mode = "http"
    elif mode == "http":
        bridge_used = "static_http"
        effective_mode = "http"
    elif mode == "mock":
        bridge_used = "mock_cdp"
        effective_mode = "mock"
    elif mode == "live":
        if resolved_browser and ws_ok:
            bridge_used = "cdp_live"
            effective_mode = "live"
        else:
            missing: list[str] = []
            if not resolved_browser:
                missing.append("chromium_binary_missing")
            if not ws_ok:
                missing.append("websockets_missing")
            bridge_fallback_reason = "live_unavailable: " + ", ".join(missing)
            if mock_transport is not None:
                bridge_used = "mock_cdp"
                effective_mode = "mock"
            else:
                bridge_used = "static_http"
                effective_mode = "http"
    else:
        # mode == "auto" without explicit web_swarm_orchestrator
        if http_fetcher is not None:
            bridge_used = "static_http"
            effective_mode = "http"
        elif mock_transport is not None:
            bridge_used = "mock_cdp"
            effective_mode = "mock"
        elif resolved_browser and ws_ok:
            bridge_used = "cdp_live"
            effective_mode = "live"
        else:
            bridge_used = "static_http"
            effective_mode = "http"
            bridge_fallback_reason = "no_browser_or_transport_available"

    use_cache = (not no_cache) and (cache_dir is not None)
    cache_key: str | None = None
    if use_cache:
        cache_key = compute_cache_key(
            url_list,
            mode=effective_mode,
            browser_path=resolved_browser if bridge_used == "cdp_live" else "",
            timeout_s=float(timeout_s),
            max_concurrency=effective_concurrency,
        )
        cached = read_cache(cache_dir, cache_key, ttl_s=cache_ttl_s)
        if cached is not None:
            cached["cache_hit"] = True
            cached["cache_key"] = cache_key
            return cached

    if not url_list:
        empty_payload: dict[str, Any] = {
            "tool": "cul_research_scout",
            "engine": "hyper_parallel",
            "mode": effective_mode,
            "honesty_label": "unit_verified",
            "urls_requested": 0,
            "urls_succeeded": 0,
            "urls_failed": 0,
            "urls_blocked": 0,
            "urls_handoff_required": 0,
            "capsules": [],
            "telemetry": {
                "max_concurrency_requested": requested_concurrency,
                "max_concurrency_effective": effective_concurrency,
                "effective_concurrency": effective_concurrency,
                "admission_mode": resolved_admission["admission_mode"],
                "host_free_ram_mb": resolved_admission["host_free_ram_mb"],
                "host_total_ram_mb": resolved_admission["host_total_ram_mb"],
                "host_cpu_count": resolved_admission["host_cpu_count"],
                "ram_headroom_mb": resolved_admission["ram_headroom_mb"],
                "ram_budget_concurrency": resolved_admission["ram_budget_concurrency"],
                "pressure_throttled": False,
                "pressure_events": 0,
                "min_observed_free_ram_mb": resolved_admission["host_free_ram_mb"],
                "domain_rate_limit_events": {},
                "max_per_domain": effective_max_per_domain,
                "max_in_flight": 0,
                "per_domain_peak": {},
                "parallel_elapsed_ms": 0.0,
                "estimated_serial_ms": 0.0,
                "wall_clock_speedup_x": 1.0,
                "serial_mode": "measured" if measure_serial else "estimated_sum",
                "bridge_used": bridge_used,
                "bridge_fallback_reason": bridge_fallback_reason,
                "source_kind_counts": {},
            },
        }
        if use_cache and cache_key is not None:
            empty_payload["cache_hit"] = False
            empty_payload["cache_key"] = cache_key
            write_cache(cache_dir, cache_key, empty_payload)
        return empty_payload

    preflight_is_mock = (bridge_used == "mock_cdp") or (
        mock_transport is not None and resolver is None
    )

    (
        capsules,
        max_in_flight,
        per_domain_peak,
        parallel_elapsed_ms,
        per_url_ms,
        final_bridge,
        runtime_fallback_reason,
        runtime_metrics,
    ) = asyncio.run(
        _run_hyper_parallel_async(
            url_list,
            bridge_used=bridge_used,
            effective_concurrency=effective_concurrency,
            effective_max_per_domain=effective_max_per_domain,
            min_host_interval_ms=float(min_host_interval_ms),
            timeout_s=float(timeout_s),
            farm_wall_clock_s=float(farm_wall_clock_s),
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=resolver,
            robots_fetcher=robots_fetcher,
            mock_transport=mock_transport,
            http_fetcher=http_fetcher,
            web_swarm_orchestrator=web_swarm_orchestrator,
            web_swarm_mod=web_swarm_mod,
            browser_path=resolved_browser or "",
            preflight_is_mock=preflight_is_mock,
            resource_probe=resource_probe,
            ram_headroom_mb=resolved_admission["ram_headroom_mb"],
        )
    )

    if runtime_fallback_reason is not None:
        bridge_fallback_reason = runtime_fallback_reason
    bridge_used = final_bridge
    if bridge_used == "mock_cdp":
        effective_mode = "mock"
    elif bridge_used == "static_http":
        effective_mode = "http"
    elif bridge_used == "cdp_live":
        effective_mode = "live"
    elif bridge_used == "web_swarm":
        effective_mode = "ghost_hands"

    if measure_serial:
        serial_res = scout_sources_hyper_parallel(
            url_list,
            mode=mode,
            max_concurrency=1,
            max_per_domain=1,
            min_host_interval_ms=min_host_interval_ms,
            timeout_s=timeout_s,
            farm_wall_clock_s=farm_wall_clock_s,
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=resolver,
            robots_fetcher=robots_fetcher,
            mock_transport=mock_transport,
            http_fetcher=http_fetcher,
            web_swarm_orchestrator=web_swarm_orchestrator,
            browser_path=browser_path,
            no_cache=True,
            measure_serial=False,
        )
        estimated_serial_ms = float(serial_res["telemetry"]["parallel_elapsed_ms"])
        serial_mode = "measured"
    else:
        estimated_serial_ms = round(sum(per_url_ms), 2)
        serial_mode = "estimated_sum"

    wall_clock_speedup_x = round(estimated_serial_ms / max(parallel_elapsed_ms, 0.001), 2)

    urls_succeeded = sum(1 for c in capsules if c["status"] == STATUS_OK)
    urls_blocked = sum(1 for c in capsules if c["status"] == STATUS_BLOCKED)
    urls_handoff_required = sum(
        1 for c in capsules if c["status"] == STATUS_HUMAN_HANDOFF_REQUIRED
    )
    urls_failed = sum(1 for c in capsules if c["status"] in (STATUS_ERROR, STATUS_TIMEOUT))

    source_kind_counts: dict[str, int] = {}
    for c in capsules:
        kind = str(c.get("source_kind") or "web")
        source_kind_counts[kind] = source_kind_counts.get(kind, 0) + 1

    is_injected_double = (
        bridge_used == "mock_cdp"
        or (bridge_used == "static_http" and http_fetcher is not None)
        or (bridge_used == "web_swarm" and web_swarm_orchestrator is not None)
    )
    honesty_label = (
        "live_verified" if (not is_injected_double and urls_succeeded > 0) else "unit_verified"
    )

    payload: dict[str, Any] = {
        "tool": "cul_research_scout",
        "engine": "hyper_parallel",
        "mode": effective_mode,
        "honesty_label": honesty_label,
        "urls_requested": len(url_list),
        "urls_succeeded": urls_succeeded,
        "urls_failed": urls_failed,
        "urls_blocked": urls_blocked,
        "urls_handoff_required": urls_handoff_required,
        "capsules": capsules,
        "telemetry": {
            "max_concurrency_requested": requested_concurrency,
            "max_concurrency_effective": effective_concurrency,
            "effective_concurrency": effective_concurrency,
            "admission_mode": resolved_admission["admission_mode"],
            "host_free_ram_mb": resolved_admission["host_free_ram_mb"],
            "host_total_ram_mb": resolved_admission["host_total_ram_mb"],
            "host_cpu_count": resolved_admission["host_cpu_count"],
            "ram_headroom_mb": resolved_admission["ram_headroom_mb"],
            "ram_budget_concurrency": resolved_admission["ram_budget_concurrency"],
            "pressure_throttled": runtime_metrics["pressure_throttled"],
            "pressure_events": runtime_metrics["pressure_events"],
            "min_observed_free_ram_mb": runtime_metrics["min_observed_free_ram_mb"],
            "domain_rate_limit_events": runtime_metrics["domain_rate_limit_events"],
            "max_per_domain": effective_max_per_domain,
            "max_in_flight": max_in_flight,
            "per_domain_peak": per_domain_peak,
            "parallel_elapsed_ms": parallel_elapsed_ms,
            "estimated_serial_ms": estimated_serial_ms,
            "wall_clock_speedup_x": wall_clock_speedup_x,
            "serial_mode": serial_mode,
            "bridge_used": bridge_used,
            "bridge_fallback_reason": bridge_fallback_reason,
            "source_kind_counts": source_kind_counts,
        },
    }
    if use_cache and cache_key is not None:
        payload["cache_hit"] = False
        payload["cache_key"] = cache_key
        write_cache(cache_dir, cache_key, payload)
    return payload


def scout_urls(
    urls: list[str],
    *,
    mode: str = "auto",
    browser_path: str = "",
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    max_concurrency: int | None = None,
    mock_transport: MockScoutCDPTransport | None = None,
    cache_dir: str | Path | None = None,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    no_cache: bool = False,
    strict_robots: bool = True,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    per_tab_timeout_s: float | None = None,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    hyper_parallel: bool = False,
    max_per_domain: int | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scout *urls* concurrently over CDP and return structured research capsules."""
    effective_timeout_s = float(per_tab_timeout_s if per_tab_timeout_s is not None else timeout_s)
    resolved_admission = resolve_effective_concurrency(
        max_concurrency,
        source_count=len(urls) or None,
        resource_probe=resource_probe,
        mode=mode,
    )
    clamped_concurrency = int(resolved_admission["effective_concurrency"])
    if hyper_parallel:
        effective_max_per_host: int | None = (
            max(1, int(max_per_domain))
            if max_per_domain is not None
            else DEFAULT_MAX_PER_DOMAIN
        )
    else:
        effective_max_per_host = (
            max(1, int(max_per_domain))
            if max_per_domain is not None
            else MAX_CONCURRENCY_PER_HOST
        )
    resolved_browser = find_browser_binary(browser_path)
    if mode == "auto":
        effective_mode = "live" if (resolved_browser and _websockets_available()) else "mock"
    else:
        effective_mode = mode

    use_cache = (not no_cache) and (cache_dir is not None)
    cache_key: str | None = None
    if use_cache:
        cache_key = compute_cache_key(
            urls,
            mode=effective_mode,
            browser_path=resolved_browser if effective_mode == "live" else "",
            timeout_s=effective_timeout_s,
            max_concurrency=clamped_concurrency,
        )
        cached = read_cache(cache_dir, cache_key, ttl_s=cache_ttl_s)
        if cached is not None:
            cached["cache_hit"] = True
            cached["cache_key"] = cache_key
            return cached

    if effective_mode == "live":
        if not resolved_browser:
            raise RuntimeError("No Chromium/Edge binary found for live CDP research scout")
        if not _websockets_available():
            raise RuntimeError(
                "Python package 'websockets' is required for live CDP research scout"
            )
        capsules = asyncio.run(
            _scout_urls_live(
                urls,
                browser_path=resolved_browser,
                timeout_s=effective_timeout_s,
                max_concurrency=clamped_concurrency,
                max_per_host=effective_max_per_host,
                farm_wall_clock_s=farm_wall_clock_s,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=resolver,
                robots_fetcher=robots_fetcher,
                resource_probe=resource_probe,
                ram_headroom_mb=resolved_admission["ram_headroom_mb"],
            )
        )
    else:
        capsules = asyncio.run(
            _scout_urls_mock(
                urls,
                timeout_s=effective_timeout_s,
                max_concurrency=clamped_concurrency,
                max_per_host=effective_max_per_host,
                farm_wall_clock_s=farm_wall_clock_s,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=resolver,
                robots_fetcher=robots_fetcher,
                mock_transport=mock_transport,
                resource_probe=resource_probe,
                ram_headroom_mb=resolved_admission["ram_headroom_mb"],
            )
        )

    err_count = sum(1 for c in capsules if c.get("error"))
    ok_count = len(capsules) - err_count
    payload: dict[str, Any] = {
        "tool": "cul_research_scout",
        "mode": effective_mode,
        "honesty_label": (
            "live_verified" if (effective_mode == "live" and ok_count > 0) else "unit_verified"
        ),
        "urls_requested": len(urls),
        "urls_succeeded": ok_count,
        "urls_failed": err_count,
        "capsules": capsules,
    }
    if use_cache and cache_key is not None:
        payload["cache_hit"] = False
        payload["cache_key"] = cache_key
        write_cache(cache_dir, cache_key, payload)
    return payload
