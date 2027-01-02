"""CDP transport abstractions, browser discovery, mock transport, and live/mock scout runners."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .capsule import _empty_capsule, _extract_host, _extract_origin, _normalize_capsule
from .constants import (
    _CAPSULE_JS,
    _DOM_READY_JS,
    DEFAULT_CONCURRENCY_BUDGET,
    DEFAULT_FARM_WALL_CLOCK_S,
    DEFAULT_PER_TAB_TIMEOUT_S,
    MAX_CONCURRENCY_PER_HOST,
    MIN_HOST_INTERVAL_MS,
    WS_MAX_SIZE_BYTES,
    CDPChannelManager,
    OwnedBrowser,
    PoolScheduler,
    TargetAllowlist,
    WebSocketCDPTransport,
    find_chromium_executable,
)
from .guards import _apply_access_block_check, _preflight_urls
from .resources import (
    _DynamicMemoryAdmissionController,
    _HostRateLimiter,
    resolve_effective_concurrency,
)


def _websockets_available() -> bool:
    """Return True if the optional ``websockets`` package is importable."""
    return importlib.util.find_spec("websockets") is not None


def find_browser_binary(browser_path: str = "") -> str | None:
    """Return *browser_path* if valid, else auto-detect a Chromium/Edge binary."""
    explicit = (browser_path or "").strip()
    if explicit:
        return explicit if Path(explicit).is_file() else None
    if find_chromium_executable is None:
        return None
    return find_chromium_executable()


def _stub_fixture_for_url(url: str) -> dict[str, Any]:
    parts = urlsplit(url)
    host = parts.netloc or url
    path = parts.path or "/"
    return {
        "title": f"Stub: {host}{path}",
        "final_url": url,
        "headings": [f"Heading for {host}", f"Section {path}"],
        "text_blocks": [f"Deterministic mock summary for {url}."],
        "code_blocks": [f"# example for {host}"],
        "links": [{"text": host, "href": url}],
        "console_errors": [],
    }


class MockScoutCDPTransport:
    """Deterministic in-memory CDP transport for browser-free research scouting."""

    def __init__(
        self,
        fixtures: dict[str, dict[str, Any]] | None = None,
        failing_urls: dict[str, str] | set[str] | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self._fixtures: dict[str, dict[str, Any]] = dict(fixtures) if fixtures else {}
        if isinstance(failing_urls, dict):
            self._failing_urls: dict[str, str] = {k: str(v) for k, v in failing_urls.items()}
        elif failing_urls:
            self._failing_urls = {u: f"Simulated failure for {u}" for u in failing_urls}
        else:
            self._failing_urls = {}
        self.delay_s = float(delay_s)
        self.in_flight = 0
        self.max_in_flight = 0
        self.host_in_flight: dict[str, int] = {}
        self.host_max_in_flight: dict[str, int] = {}
        self.total_sent = 0
        self._session_urls: dict[str, str] = {}

    def bind_session(self, session_id: str, url: str) -> None:
        """Associate a mock CDP ``session_id`` with a target URL."""
        self._session_urls[session_id] = url

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        method = payload.get("method", "")
        params = payload.get("params") or {}
        session_id = str(payload.get("sessionId", ""))
        url = self._session_urls.get(session_id, str(params.get("url", "")))
        host = _extract_host(url)
        is_tab_cmd = method != "Target.closeTarget"

        self.total_sent += 1
        if is_tab_cmd:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            if host:
                cur = self.host_in_flight.get(host, 0) + 1
                self.host_in_flight[host] = cur
                if cur > self.host_max_in_flight.get(host, 0):
                    self.host_max_in_flight[host] = cur
        try:
            if self.delay_s > 0:
                await asyncio.sleep(self.delay_s)

            if method == "Page.navigate":
                nav_url = str(params.get("url", url))
                if session_id:
                    self._session_urls[session_id] = nav_url
                if nav_url in self._failing_urls:
                    raise RuntimeError(self._failing_urls[nav_url])
                return {
                    "id": payload["id"],
                    "sessionId": session_id,
                    "result": {"frameId": f"frame-{session_id}", "url": nav_url},
                }

            if url in self._failing_urls:
                raise RuntimeError(self._failing_urls[url])

            if method == "Runtime.enable":
                return {
                    "id": payload["id"],
                    "sessionId": session_id,
                    "result": {},
                }

            if method == "Runtime.evaluate":
                fixture = self._fixtures.get(url) or _stub_fixture_for_url(url)
                return {
                    "id": payload["id"],
                    "sessionId": session_id,
                    "result": {"result": {"type": "object", "value": fixture}},
                }

            return {
                "id": payload["id"],
                "sessionId": session_id,
                "result": {"ok": True, "method": method},
            }
        finally:
            if is_tab_cmd:
                self.in_flight -= 1
                if host:
                    self.host_in_flight[host] = max(0, self.host_in_flight.get(host, 1) - 1)


async def _wait_for_dom_ready(
    mgr: CDPChannelManager,
    session_id: str,
    url: str,
    *,
    timeout_s: float,
    poll_interval_s: float = 0.05,
) -> bool:
    """Poll document.readyState until the navigated page finishes loading."""
    target_is_blank = (url or "").strip().lower() == "about:blank"
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        res = await asyncio.wait_for(
            mgr.send_command(
                session_id,
                "Runtime.evaluate",
                {"expression": _DOM_READY_JS, "returnByValue": True},
                timeout=max(0.1, remaining),
            ),
            timeout=max(0.1, remaining),
        )
        val = (
            res.get("result", {}).get("result", {}).get("value")
            if isinstance(res, dict)
            else None
        )
        if isinstance(val, dict):
            ready_state = str(val.get("readyState", ""))
            href = str(val.get("href", "")).strip().lower()
            navigated = target_is_blank or (href != "" and href != "about:blank")
            if navigated and ready_state == "complete":
                return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(min(poll_interval_s, max(0.0, deadline - time.monotonic())))


async def _scout_single_tab(
    mgr: CDPChannelManager,
    session_id: str,
    url: str,
    *,
    timeout_s: float,
    is_mock: bool,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(
            mgr.send_command(session_id, "Runtime.enable", {}, timeout=timeout_s),
            timeout=timeout_s,
        )
        await asyncio.wait_for(
            mgr.send_command(session_id, "Page.navigate", {"url": url}, timeout=timeout_s),
            timeout=timeout_s,
        )
        if not is_mock:
            await _wait_for_dom_ready(mgr, session_id, url, timeout_s=timeout_s)
        eval_res = await asyncio.wait_for(
            mgr.send_command(
                session_id,
                "Runtime.evaluate",
                {"expression": _CAPSULE_JS, "returnByValue": True},
                timeout=timeout_s,
            ),
            timeout=timeout_s,
        )
        raw_val = (
            eval_res.get("result", {}).get("result", {}).get("value")
            if isinstance(eval_res, dict)
            else None
        )
        elapsed_ms = 0.0 if is_mock else round((time.perf_counter() - t0) * 1000.0, 2)
        capsule = _normalize_capsule(
            url,
            raw_val if isinstance(raw_val, dict) else None,
            elapsed_ms=elapsed_ms,
        )
        http_status = raw_val.get("http_status") if isinstance(raw_val, dict) else None
        status_int = (
            http_status if isinstance(http_status, int) and not isinstance(http_status, bool) else None
        )
        return _apply_access_block_check(capsule, http_status=status_int)
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = 0.0 if is_mock else round((time.perf_counter() - t0) * 1000.0, 2)
        return _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)


def _create_ws_transport(ws_url: str, *, timeout_s: float) -> WebSocketCDPTransport:
    kwargs: dict[str, Any] = {
        "connect_timeout": timeout_s,
        "command_timeout": timeout_s,
    }
    sig = inspect.signature(WebSocketCDPTransport.__init__)
    if "max_size" in sig.parameters:
        kwargs["max_size"] = WS_MAX_SIZE_BYTES
    return WebSocketCDPTransport(ws_url, **kwargs)


async def _gather_with_wall_clock(
    urls: list[str],
    coros: list[Any],
    *,
    farm_wall_clock_s: float,
) -> list[dict[str, Any]]:
    tasks = [asyncio.create_task(c) for c in coros]
    try:
        return list(await asyncio.wait_for(asyncio.gather(*tasks), timeout=farm_wall_clock_s))
    except asyncio.TimeoutError:
        for task in tasks:
            if not task.done():
                task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        capsules: list[dict[str, Any]] = []
        for url, res in zip(urls, results):
            if isinstance(res, dict):
                capsules.append(res)
            elif isinstance(res, asyncio.CancelledError):
                capsules.append(
                    _empty_capsule(url, error=f"Farm wall-clock timeout ({farm_wall_clock_s}s)")
                )
            else:
                capsules.append(_empty_capsule(url, error=str(res)))
        return capsules


async def _scout_urls_mock(
    urls: list[str],
    *,
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    max_concurrency: int | None = DEFAULT_CONCURRENCY_BUDGET,
    max_per_host: int | None = MAX_CONCURRENCY_PER_HOST,
    min_host_interval_ms: float = MIN_HOST_INTERVAL_MS,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    mock_transport: MockScoutCDPTransport | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    ram_headroom_mb: float | None = None,
) -> list[dict[str, Any]]:
    allowed_entries, slots = _preflight_urls(
        urls,
        is_mock=True,
        strict_robots=strict_robots,
        allow_private=allow_private,
        resolver=resolver,
        robots_fetcher=robots_fetcher,
    )
    if not allowed_entries:
        return [s for s in slots if s is not None]

    resolved = resolve_effective_concurrency(
        max_concurrency,
        source_count=len(allowed_entries),
        resource_probe=resource_probe,
        mode="mock",
    )
    clamped_concurrency = resolved["effective_concurrency"]
    eff_headroom = ram_headroom_mb if ram_headroom_mb is not None else resolved["ram_headroom_mb"]
    admission = _DynamicMemoryAdmissionController(
        resource_probe=resource_probe,
        headroom_mb=eff_headroom,
    )
    transport = mock_transport if mock_transport is not None else MockScoutCDPTransport()
    origins = tuple(dict.fromkeys(_extract_origin(u) for _, u in allowed_entries))
    allowlist = TargetAllowlist(allowed_origins=origins)
    mgr = CDPChannelManager(transport, allowlist)
    global_sem = asyncio.Semaphore(clamped_concurrency)
    host_limiter = _HostRateLimiter(
        max_per_host=max_per_host,
        min_interval_ms=min_host_interval_ms,
    )

    async def _run_one(idx: int, url: str) -> dict[str, Any]:
        host = _extract_host(url)
        async with global_sem, host_limiter.semaphore(host):
            await admission.acquire()
            try:
                await host_limiter.wait_turn(host)
                tid = f"mock-target-{idx}"
                sid = f"mock-session-{idx}"
                origin = _extract_origin(url)
                transport.bind_session(sid, url)
                mgr.register_tab(tid, sid, origin, url=url)
                try:
                    return await _scout_single_tab(
                        mgr,
                        sid,
                        url,
                        timeout_s=timeout_s,
                        is_mock=True,
                    )
                finally:
                    mgr.unregister_tab(sid)
            finally:
                await admission.release()

    allowed_urls = [u for _, u in allowed_entries]
    results = await _gather_with_wall_clock(
        allowed_urls,
        [_run_one(idx, url) for idx, url in allowed_entries],
        farm_wall_clock_s=farm_wall_clock_s,
    )
    for (idx, _url), capsule in zip(allowed_entries, results):
        slots[idx] = capsule
    return [s for s in slots if s is not None]


async def _scout_urls_live(
    urls: list[str],
    *,
    browser_path: str,
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    max_concurrency: int | None = DEFAULT_CONCURRENCY_BUDGET,
    max_per_host: int | None = MAX_CONCURRENCY_PER_HOST,
    min_host_interval_ms: float = MIN_HOST_INTERVAL_MS,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    ram_headroom_mb: float | None = None,
) -> list[dict[str, Any]]:
    allowed_entries, slots = _preflight_urls(
        urls,
        is_mock=False,
        strict_robots=strict_robots,
        allow_private=allow_private,
        resolver=resolver,
        robots_fetcher=robots_fetcher,
    )
    if not allowed_entries:
        # Fail-closed: never launch a browser if every URL was blocked.
        return [s for s in slots if s is not None]

    resolved = resolve_effective_concurrency(
        max_concurrency,
        source_count=len(allowed_entries),
        resource_probe=resource_probe,
        mode="live",
    )
    clamped_concurrency = resolved["effective_concurrency"]
    eff_headroom = ram_headroom_mb if ram_headroom_mb is not None else resolved["ram_headroom_mb"]
    admission = _DynamicMemoryAdmissionController(
        resource_probe=resource_probe,
        headroom_mb=eff_headroom,
    )
    scheduler = PoolScheduler(":memory:")
    try:
        with OwnedBrowser(browser_path, headless=True, startup_timeout=timeout_s) as browser:
            transport = _create_ws_transport(browser.browser_ws_url, timeout_s=timeout_s)
            await transport.connect()
            try:
                origins = tuple(dict.fromkeys(_extract_origin(u) for _, u in allowed_entries))
                allowlist = TargetAllowlist(allowed_origins=origins)
                mgr = CDPChannelManager(transport, allowlist)
                global_sem = asyncio.Semaphore(clamped_concurrency)
                host_limiter = _HostRateLimiter(
                    max_per_host=max_per_host,
                    min_interval_ms=min_host_interval_ms,
                )
                cmd_id_counter = 1_000_000
                cmd_id_lock = asyncio.Lock()

                async def _send_browser(method: str, params: dict[str, Any]) -> dict[str, Any]:
                    nonlocal cmd_id_counter
                    async with cmd_id_lock:
                        cmd_id_counter += 1
                        cmd_id = cmd_id_counter
                    return await asyncio.wait_for(
                        transport.send({"id": cmd_id, "method": method, "params": params}),
                        timeout=timeout_s,
                    )

                async def _run_one(url: str) -> dict[str, Any]:
                    host = _extract_host(url)
                    origin = _extract_origin(url)
                    async with global_sem, host_limiter.semaphore(host):
                        await admission.acquire()
                        try:
                            await host_limiter.wait_turn(host)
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
                                    "Target.createTarget",
                                    {"url": "about:blank"},
                                )
                                target_id = created["result"]["targetId"]
                                attached = await _send_browser(
                                    "Target.attachToTarget",
                                    {"targetId": target_id, "flatten": True},
                                )
                                session_id = attached["result"]["sessionId"]
                                mgr.register_tab(target_id, session_id, origin, url=url)
                                capsule = await _scout_single_tab(
                                    mgr,
                                    session_id,
                                    url,
                                    timeout_s=timeout_s,
                                    is_mock=False,
                                )
                                if capsule.get("error"):
                                    scheduler.record_failure(origin)
                                else:
                                    scheduler.record_success(origin)
                                return capsule
                            except Exception as exc:  # noqa: BLE001
                                scheduler.record_failure(origin)
                                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                                return _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)
                            finally:
                                if session_id is not None:
                                    mgr.unregister_tab(session_id)
                                if target_id is not None:
                                    try:
                                        await _send_browser(
                                            "Target.closeTarget",
                                            {"targetId": target_id},
                                        )
                                    except Exception:  # noqa: BLE001, S110
                                        pass
                                if lease is not None:
                                    try:
                                        scheduler.release_lease(lease.lease_id)
                                    except Exception:  # noqa: BLE001, S110
                                        pass
                        finally:
                            await admission.release()

                allowed_urls = [u for _, u in allowed_entries]
                results = await _gather_with_wall_clock(
                    allowed_urls,
                    [_run_one(url) for _, url in allowed_entries],
                    farm_wall_clock_s=farm_wall_clock_s,
                )
                for (idx, _url), capsule in zip(allowed_entries, results):
                    slots[idx] = capsule
            finally:
                await transport.close()
    finally:
        scheduler.close()

    return [s for s in slots if s is not None]
