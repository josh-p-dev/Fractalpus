"""Hyper-parallel async runner coordinating web_swarm, mock_cdp, cdp_live, and static_http."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from typing import Any

from .bridges import (
    _invoke_http_fetcher,
    _normalize_http_result_to_capsule,
    _run_web_swarm_bridge,
)
from .capsule import (
    _empty_capsule,
    _enrich_hyper_capsule,
    _extract_host,
    _extract_origin,
)
from .constants import (
    CDPChannelManager,
    OwnedBrowser,
    PoolScheduler,
    TargetAllowlist,
)
from .guards import _preflight_urls
from .resources import (
    _DynamicMemoryAdmissionController,
    _HostRateLimiter,
    parse_retry_after_seconds,
)
from .transport import (
    MockScoutCDPTransport,
    _create_ws_transport,
    _scout_single_tab,
)


async def _run_hyper_parallel_async(
    urls: list[str],
    *,
    bridge_used: str,
    effective_concurrency: int,
    effective_max_per_domain: int | None,
    min_host_interval_ms: float,
    timeout_s: float,
    farm_wall_clock_s: float,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
    mock_transport: MockScoutCDPTransport | None,
    http_fetcher: Callable[..., Mapping[str, Any]] | None,
    web_swarm_orchestrator: Any | None,
    web_swarm_mod: Any | None,
    browser_path: str,
    preflight_is_mock: bool,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    ram_headroom_mb: float | None = None,
) -> tuple[
    list[dict[str, Any]],
    int,
    dict[str, int],
    float,
    list[float],
    str,
    str | None,
    dict[str, Any],
]:
    allowed_entries, raw_slots = _preflight_urls(
        urls,
        is_mock=preflight_is_mock,
        strict_robots=strict_robots,
        allow_private=allow_private,
        resolver=resolver,
        robots_fetcher=robots_fetcher,
    )
    slots: list[dict[str, Any] | None] = [
        _enrich_hyper_capsule(s) if s is not None else None for s in raw_slots
    ]
    empty_runtime = {
        "pressure_throttled": False,
        "pressure_events": 0,
        "min_observed_free_ram_mb": None,
        "domain_rate_limit_events": {},
    }
    if not allowed_entries:
        final = [s for s in slots if s is not None]
        return final, 0, {}, 0.0, [0.0] * len(final), bridge_used, None, empty_runtime

    t_parallel_start = time.perf_counter()
    active_bridge = bridge_used
    fallback_reason: str | None = None
    max_in_flight = 0
    domain_in_flight: dict[str, int] = {}
    per_domain_peak: dict[str, int] = {}
    per_url_ms: list[float] = [0.0] * len(urls)

    if active_bridge == "web_swarm":
        try:
            sw_caps, sw_elapsed, sw_peak, sw_dom_peak = await _run_web_swarm_bridge(
                allowed_entries,
                orchestrator=web_swarm_orchestrator,
                web_swarm_mod=web_swarm_mod,
                max_concurrency=effective_concurrency,
                max_per_domain=effective_max_per_domain,
                timeout_s=timeout_s,
                farm_wall_clock_s=farm_wall_clock_s,
            )
            for idx, cap in sw_caps.items():
                slots[idx] = cap
                per_url_ms[idx] = sw_elapsed.get(idx, 0.0)
            parallel_elapsed_ms = round((time.perf_counter() - t_parallel_start) * 1000.0, 2)
            return (
                [s for s in slots if s is not None],
                sw_peak,
                sw_dom_peak,
                parallel_elapsed_ms,
                per_url_ms,
                "web_swarm",
                None,
                empty_runtime,
            )
        except Exception as exc:  # noqa: BLE001
            fallback_reason = f"web_swarm_error: {type(exc).__name__}: {exc}"
            active_bridge = "mock_cdp" if mock_transport is not None else "static_http"

    in_flight = 0
    global_sem = asyncio.Semaphore(effective_concurrency)
    host_limiter = _HostRateLimiter(
        max_per_host=effective_max_per_domain,
        min_interval_ms=min_host_interval_ms,
    )
    admission = _DynamicMemoryAdmissionController(
        resource_probe=resource_probe,
        headroom_mb=ram_headroom_mb,
    )

    if active_bridge == "mock_cdp":
        transport = mock_transport if mock_transport is not None else MockScoutCDPTransport()
        origins = tuple(dict.fromkeys(_extract_origin(u) for _, u in allowed_entries))
        allowlist = TargetAllowlist(allowed_origins=origins)
        mgr = CDPChannelManager(transport, allowlist)

        async def _run_mock_one(idx: int, url: str) -> tuple[int, dict[str, Any]]:
            nonlocal in_flight, max_in_flight
            host = _extract_host(url)
            # Politeness invariant: acquire per-domain semaphore BEFORE global semaphore.
            async with host_limiter.semaphore(host), global_sem:
                await admission.acquire()
                try:
                    await host_limiter.wait_turn(host)
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                    cur_dom = domain_in_flight.get(host, 0) + 1
                    domain_in_flight[host] = cur_dom
                    if cur_dom > per_domain_peak.get(host, 0):
                        per_domain_peak[host] = cur_dom
                    t0 = time.perf_counter()
                    tid = f"hyper-target-{idx}"
                    sid = f"hyper-session-{idx}"
                    origin = _extract_origin(url)
                    transport.bind_session(sid, url)
                    mgr.register_tab(tid, sid, origin, url=url)
                    try:
                        cap = await _scout_single_tab(
                            mgr,
                            sid,
                            url,
                            timeout_s=timeout_s,
                            is_mock=True,
                        )
                    except asyncio.TimeoutError:
                        cap = _empty_capsule(url, error=f"timeout after {timeout_s}s")
                    except Exception as exc:  # noqa: BLE001
                        cap = _empty_capsule(url, error=str(exc))
                    finally:
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        mgr.unregister_tab(sid)
                        in_flight = max(0, in_flight - 1)
                        domain_in_flight[host] = max(0, domain_in_flight.get(host, 1) - 1)
                    cap["elapsed_ms"] = elapsed_ms
                    return idx, _enrich_hyper_capsule(cap)
                finally:
                    await admission.release()

        tasks = [asyncio.create_task(_run_mock_one(idx, url)) for idx, url in allowed_entries]
        try:
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=farm_wall_clock_s)
        except asyncio.TimeoutError:
            for t in tasks:
                if not t.done():
                    t.cancel()
            raw_res = await asyncio.gather(*tasks, return_exceptions=True)
            for (idx, url), res in zip(allowed_entries, raw_res):
                if isinstance(res, tuple):
                    _, cap = res
                elif isinstance(res, asyncio.CancelledError):
                    cap = _enrich_hyper_capsule(
                        _empty_capsule(url, error=f"Farm wall-clock timeout ({farm_wall_clock_s}s)")
                    )
                else:
                    cap = _enrich_hyper_capsule(_empty_capsule(url, error=str(res)))
                slots[idx] = cap
                per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)
        else:
            for idx, cap in results:
                slots[idx] = cap
                per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)

    elif active_bridge == "cdp_live":
        scheduler = PoolScheduler(":memory:")
        try:
            with OwnedBrowser(browser_path, headless=True, startup_timeout=timeout_s) as browser:
                ws_transport = _create_ws_transport(browser.browser_ws_url, timeout_s=timeout_s)
                await ws_transport.connect()
                try:
                    origins = tuple(dict.fromkeys(_extract_origin(u) for _, u in allowed_entries))
                    allowlist = TargetAllowlist(allowed_origins=origins)
                    mgr = CDPChannelManager(ws_transport, allowlist)
                    cmd_id_counter = 2_000_000
                    cmd_id_lock = asyncio.Lock()

                    async def _send_browser(method: str, params: dict[str, Any]) -> dict[str, Any]:
                        nonlocal cmd_id_counter
                        async with cmd_id_lock:
                            cmd_id_counter += 1
                            cmd_id = cmd_id_counter
                        return await asyncio.wait_for(
                            ws_transport.send({"id": cmd_id, "method": method, "params": params}),
                            timeout=timeout_s,
                        )

                    async def _run_live_one(idx: int, url: str) -> tuple[int, dict[str, Any]]:
                        nonlocal in_flight, max_in_flight
                        host = _extract_host(url)
                        origin = _extract_origin(url)
                        async with host_limiter.semaphore(host), global_sem:
                            await host_limiter.wait_turn(host)
                            in_flight += 1
                            max_in_flight = max(max_in_flight, in_flight)
                            cur_dom = domain_in_flight.get(host, 0) + 1
                            domain_in_flight[host] = cur_dom
                            if cur_dom > per_domain_peak.get(host, 0):
                                per_domain_peak[host] = cur_dom
                            t0 = time.perf_counter()
                            target_id: str | None = None
                            session_id: str | None = None
                            lease = None
                            try:
                                lease = scheduler.acquire_lease(
                                    worker_id=f"scout-{host}",
                                    app_origin=origin,
                                    tier=1,
                                    ttl_sec=max(30.0, timeout_s * 2.0),
                                )
                                created = await _send_browser(
                                    "Target.createTarget", {"url": "about:blank"}
                                )
                                target_id = created["result"]["targetId"]
                                attached = await _send_browser(
                                    "Target.attachToTarget",
                                    {"targetId": target_id, "flatten": True},
                                )
                                session_id = attached["result"]["sessionId"]
                                mgr.register_tab(target_id, session_id, origin, url=url)
                                cap = await _scout_single_tab(
                                    mgr,
                                    session_id,
                                    url,
                                    timeout_s=timeout_s,
                                    is_mock=False,
                                )
                                if cap.get("error"):
                                    scheduler.record_failure(origin)
                                else:
                                    scheduler.record_success(origin)
                            except Exception as exc:  # noqa: BLE001
                                scheduler.record_failure(origin)
                                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                                cap = _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)
                            finally:
                                if session_id is not None:
                                    mgr.unregister_tab(session_id)
                                if target_id is not None:
                                    try:
                                        await _send_browser(
                                            "Target.closeTarget", {"targetId": target_id}
                                        )
                                    except Exception:  # noqa: BLE001, S110
                                        pass
                                if lease is not None:
                                    try:
                                        scheduler.release_lease(lease.lease_id)
                                    except Exception:  # noqa: BLE001, S110
                                        pass
                                in_flight = max(0, in_flight - 1)
                                domain_in_flight[host] = max(0, domain_in_flight.get(host, 1) - 1)
                            return idx, _enrich_hyper_capsule(cap)

                    tasks = [
                        asyncio.create_task(_run_live_one(idx, url)) for idx, url in allowed_entries
                    ]
                    try:
                        results = await asyncio.wait_for(
                            asyncio.gather(*tasks), timeout=farm_wall_clock_s
                        )
                    except asyncio.TimeoutError:
                        for t in tasks:
                            if not t.done():
                                t.cancel()
                        raw_res = await asyncio.gather(*tasks, return_exceptions=True)
                        for (idx, url), res in zip(allowed_entries, raw_res):
                            if isinstance(res, tuple):
                                _, cap = res
                            elif isinstance(res, asyncio.CancelledError):
                                cap = _enrich_hyper_capsule(
                                    _empty_capsule(
                                        url, error=f"Farm wall-clock timeout ({farm_wall_clock_s}s)"
                                    )
                                )
                            else:
                                cap = _enrich_hyper_capsule(_empty_capsule(url, error=str(res)))
                            slots[idx] = cap
                            per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)
                    else:
                        for idx, cap in results:
                            slots[idx] = cap
                            per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)
                finally:
                    await ws_transport.close()
        finally:
            scheduler.close()

    else:
        # static_http bridge
        async def _run_http_one(idx: int, url: str) -> tuple[int, dict[str, Any]]:
            nonlocal in_flight, max_in_flight
            host = _extract_host(url)
            # Politeness invariant: acquire per-domain semaphore BEFORE global semaphore.
            async with host_limiter.semaphore(host), global_sem:
                await admission.acquire()
                try:
                    await host_limiter.wait_turn(host)
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                    cur_dom = domain_in_flight.get(host, 0) + 1
                    domain_in_flight[host] = cur_dom
                    if cur_dom > per_domain_peak.get(host, 0):
                        per_domain_peak[host] = cur_dom
                    t0 = time.perf_counter()
                    raw_sha = ""
                    try:
                        raw = await asyncio.wait_for(
                            _invoke_http_fetcher(
                                http_fetcher,
                                url,
                                timeout_s=timeout_s,
                                strict_robots=strict_robots,
                                allow_private=allow_private,
                                resolver=resolver,
                                robots_fetcher=robots_fetcher,
                            ),
                            timeout=timeout_s,
                        )
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        if isinstance(raw, Mapping) and raw.get("http_status") == 429:
                            retry_raw = raw.get("retry_after")
                            if retry_raw is None and isinstance(raw.get("headers"), Mapping):
                                hdrs = raw["headers"]
                                retry_raw = hdrs.get("Retry-After") or hdrs.get("retry-after")
                            host_limiter.record_rate_limit(
                                host, parse_retry_after_seconds(retry_raw)
                            )
                        cap, raw_sha = _normalize_http_result_to_capsule(
                            url, raw, elapsed_ms=elapsed_ms
                        )
                    except asyncio.TimeoutError:
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        cap = _empty_capsule(
                            url, error=f"timeout after {timeout_s}s", elapsed_ms=elapsed_ms
                        )
                    except Exception as exc:  # noqa: BLE001
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        cap = _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)
                    finally:
                        in_flight = max(0, in_flight - 1)
                        domain_in_flight[host] = max(0, domain_in_flight.get(host, 1) - 1)
                    return idx, _enrich_hyper_capsule(cap, raw_content_sha256=raw_sha)
                finally:
                    await admission.release()

        tasks = [asyncio.create_task(_run_http_one(idx, url)) for idx, url in allowed_entries]
        try:
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=farm_wall_clock_s)
        except asyncio.TimeoutError:
            for t in tasks:
                if not t.done():
                    t.cancel()
            raw_res = await asyncio.gather(*tasks, return_exceptions=True)
            for (idx, url), res in zip(allowed_entries, raw_res):
                if isinstance(res, tuple):
                    _, cap = res
                elif isinstance(res, asyncio.CancelledError):
                    cap = _enrich_hyper_capsule(
                        _empty_capsule(url, error=f"Farm wall-clock timeout ({farm_wall_clock_s}s)")
                    )
                else:
                    cap = _enrich_hyper_capsule(_empty_capsule(url, error=str(res)))
                slots[idx] = cap
                per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)
        else:
            for idx, cap in results:
                slots[idx] = cap
                per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)

    parallel_elapsed_ms = round((time.perf_counter() - t_parallel_start) * 1000.0, 2)
    runtime_metrics = {
        "pressure_throttled": admission.pressure_throttled,
        "pressure_events": admission.pressure_events,
        "min_observed_free_ram_mb": admission.min_observed_free_ram_mb,
        "domain_rate_limit_events": dict(host_limiter.rate_limit_events),
    }
    return (
        [s for s in slots if s is not None],
        max_in_flight,
        per_domain_peak,
        parallel_elapsed_ms,
        per_url_ms,
        active_bridge,
        fallback_reason,
        runtime_metrics,
    )
