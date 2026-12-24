#!/usr/bin/env python3
"""Concurrent multi-tab CDP research scout for fractalpus.cul.cdp_channel.

Extracts compact, sanitized JSON research capsules (title, headings, text
blocks, code blocks, links, console errors) across multiple URLs in parallel
without stealing window or cursor focus.

Modes:
- ``mock``: Deterministic in-memory ``MockScoutCDPTransport`` (no browser needed).
- ``live``: Headless Chromium/Edge via ``OwnedBrowser`` +
  ``WebSocketCDPTransport`` + ``CDPChannelManager``, multiplexing flattened
  ``sessionId`` commands over a single browser-level WebSocket.
- ``auto``: Uses ``live`` when a Chromium/Edge binary and ``websockets`` are
  available, otherwise falls back to ``mock``.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import inspect
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

try:
    from _sibling_loader import load_sibling_module
except ImportError:
    _loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    _spec = importlib.util.spec_from_file_location("_sibling_loader", _loader_path)
    if _spec is None or _spec.loader is None:
        raise ImportError(f"Could not load _sibling_loader from {_loader_path}")
    _loader_mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_loader_mod)
    load_sibling_module = _loader_mod.load_sibling_module

_cache = load_sibling_module("cul_scout_cache")
DEFAULT_CACHE_TTL_S = _cache.DEFAULT_CACHE_TTL_S
compute_cache_key = _cache.compute_cache_key
read_cache = _cache.read_cache
write_cache = _cache.write_cache

from fractalpus.cul.cdp_channel import (  # noqa: E402
    CDPChannelManager,
    OwnedBrowser,
    TargetAllowlist,
    WebSocketCDPTransport,
    find_chromium_executable,
)
from fractalpus.cul.pool_scheduler import PoolScheduler  # noqa: E402

# R6 strict concurrency / timeout / size bounds
DEFAULT_MAX_TABS = 8
HARD_CAP_TABS = 16
MAX_CONCURRENCY_PER_HOST = 2
MIN_HOST_INTERVAL_MS = 500
DEFAULT_PER_TAB_TIMEOUT_S = 15.0
DEFAULT_FARM_WALL_CLOCK_S = 120.0
WS_MAX_SIZE_BYTES = 16 * 1024 * 1024

MAX_BLOCK_CHARS = 2000
MAX_PAGE_CHARS = 32000
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_DEFAULT_USER_AGENT = "FractalpusScout/3.0"

_CAPSULE_JS = """(() => {
  const MAX_BLOCK_CHARS = 2000;
  const MAX_PAGE_CHARS = 32000;
  const ZW_RE = /[\\u200b\\u200c\\u200d\\u2060\\ufeff]/g;
  const FORBIDDEN_SELECTOR = 'script,style,noscript,template';
  const cleanText = (el, maxLen, collapseWs) => {
    if (!el) return '';
    const clone = el.cloneNode(true);
    clone.querySelectorAll(FORBIDDEN_SELECTOR).forEach(node => node.remove());
    let text = (clone.textContent || '').replace(ZW_RE, '');
    if (collapseWs) text = text.replace(/\\s+/g, ' ');
    text = text.trim();
    return text.length > maxLen ? text.slice(0, maxLen) : text;
  };
  let usedChars = 0;
  const takeBudget = (str) => {
    if (!str) return '';
    const remaining = MAX_PAGE_CHARS - usedChars;
    if (remaining <= 0) return '';
    const out = str.length > remaining ? str.slice(0, remaining) : str;
    usedChars += out.length;
    return out;
  };
  const isInsideForbidden = (el) => Boolean(el && el.closest && el.closest(FORBIDDEN_SELECTOR));
  const title = takeBudget((document.title || '').replace(ZW_RE, '').trim().slice(0, MAX_BLOCK_CHARS));
  const headings = [];
  for (const el of Array.from(document.querySelectorAll('h1,h2,h3'))) {
    if (headings.length >= 40 || usedChars >= MAX_PAGE_CHARS) break;
    if (isInsideForbidden(el)) continue;
    const t = takeBudget(cleanText(el, MAX_BLOCK_CHARS, true));
    if (t) headings.push(t);
  }
  const text_blocks = [];
  for (const el of Array.from(document.querySelectorAll('p,li,article'))) {
    if (text_blocks.length >= 60 || usedChars >= MAX_PAGE_CHARS) break;
    if (isInsideForbidden(el)) continue;
    const t = takeBudget(cleanText(el, MAX_BLOCK_CHARS, true));
    if (t) text_blocks.push(t);
  }
  const code_blocks = [];
  for (const el of Array.from(document.querySelectorAll('pre,code'))) {
    if (code_blocks.length >= 30 || usedChars >= MAX_PAGE_CHARS) break;
    if (isInsideForbidden(el)) continue;
    const t = takeBudget(cleanText(el, MAX_BLOCK_CHARS, false));
    if (t) code_blocks.push(t);
  }
  const links = [];
  for (const el of Array.from(document.querySelectorAll('a[href]'))) {
    if (links.length >= 50) break;
    if (isInsideForbidden(el)) continue;
    const href = (el.getAttribute('href') || '').replace(ZW_RE, '').trim();
    if (!href) continue;
    links.push({ text: cleanText(el, 120, true), href });
  }
  const final_url = (location && location.href) ? String(location.href) : '';
  return {
    title,
    final_url,
    headings,
    text_blocks,
    code_blocks,
    links,
    console_errors: Array.isArray(window.__culConsoleErrors)
      ? window.__culConsoleErrors.slice(0, 20).map(e => String(e).replace(ZW_RE, '').slice(0, MAX_BLOCK_CHARS))
      : []
  };
})()"""

_DOM_READY_JS = (
    "(() => ({ readyState: document.readyState || '', href: (location && location.href) || '' }))()"
)


def _load_url_guard() -> Any:
    """Lazy-load sibling ``cul_url_guard`` module."""
    return load_sibling_module("cul_url_guard")


def _websockets_available() -> bool:
    """Return True if the optional ``websockets`` package is importable."""
    return importlib.util.find_spec("websockets") is not None


def find_browser_binary(browser_path: str = "") -> str | None:
    """Return *browser_path* if valid, else auto-detect a Chromium/Edge binary."""
    explicit = (browser_path or "").strip()
    if explicit:
        return explicit if Path(explicit).is_file() else None
    return find_chromium_executable()


def _clamp_max_concurrency(value: int) -> int:
    return max(1, min(HARD_CAP_TABS, int(value)))


def _strip_zero_width(text: str) -> str:
    return _ZERO_WIDTH_RE.sub("", text)


def _extract_origin(url: str) -> str:
    """Return ``about:blank`` for ``about:blank``, else ``scheme://netloc``."""
    raw = (url or "").strip()
    if raw.lower() == "about:blank":
        return "about:blank"
    parts = urlsplit(raw)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme.lower()}://{parts.netloc.lower()}"
    return raw


def _extract_host(url: str) -> str:
    parts = urlsplit((url or "").strip())
    return (parts.hostname or parts.netloc or "").lower()


def _empty_capsule(
    url: str,
    *,
    error: str | None = None,
    elapsed_ms: float = 0.0,
    block_reason: str | None = None,
    final_url: str | None = None,
) -> dict[str, Any]:
    return {
        "url": url,
        "final_url": url if final_url is None else str(final_url),
        "title": "",
        "headings": [],
        "text_blocks": [],
        "code_blocks": [],
        "links": [],
        "console_errors": [],
        "elapsed_ms": elapsed_ms,
        "error": error,
        "block_reason": block_reason,
    }


def _normalize_capsule(
    url: str,
    raw: dict[str, Any] | None,
    *,
    elapsed_ms: float = 0.0,
    error: str | None = None,
    block_reason: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _empty_capsule(
            url,
            error=error,
            elapsed_ms=elapsed_ms,
            block_reason=block_reason,
        )

    used_chars = 0

    def _cap_text(value: Any, *, max_len: int = MAX_BLOCK_CHARS) -> str:
        nonlocal used_chars
        cleaned = _strip_zero_width(str(value))
        if len(cleaned) > max_len:
            cleaned = cleaned[:max_len]
        remaining = MAX_PAGE_CHARS - used_chars
        if remaining <= 0:
            return ""
        if len(cleaned) > remaining:
            cleaned = cleaned[:remaining]
        used_chars += len(cleaned)
        return cleaned

    title = _cap_text(raw.get("title", ""))
    headings = [t for h in (raw.get("headings") or [])[:40] if (t := _cap_text(h))]
    text_blocks = [t for tb in (raw.get("text_blocks") or [])[:60] if (t := _cap_text(tb))]
    code_blocks = [t for cb in (raw.get("code_blocks") or [])[:30] if (t := _cap_text(cb))]
    links: list[dict[str, str]] = []
    for item in (raw.get("links") or [])[:50]:
        if isinstance(item, dict):
            href = _strip_zero_width(str(item.get("href", ""))).strip()
            text = _strip_zero_width(str(item.get("text", "")))[:120]
            if href:
                links.append({"text": text, "href": href})
        elif isinstance(item, str):
            href = _strip_zero_width(item).strip()
            if href:
                links.append({"text": "", "href": href})
    console_errors = [
        _strip_zero_width(str(e))[:MAX_BLOCK_CHARS]
        for e in (raw.get("console_errors") or [])[:20]
    ]
    final_url = _strip_zero_width(str(raw.get("final_url") or url)).strip() or url

    return {
        "url": url,
        "final_url": final_url,
        "title": title,
        "headings": headings,
        "text_blocks": text_blocks,
        "code_blocks": code_blocks,
        "links": links,
        "console_errors": console_errors,
        "elapsed_ms": elapsed_ms,
        "error": error,
        "block_reason": block_reason,
    }


def _default_mock_resolver(_hostname: str) -> list[str]:
    """Synthetic public-IP resolver for offline mock mode.

    IP literals and ``localhost``/``.local`` are rejected by ``cul_url_guard``
    before this resolver is consulted.
    """
    return ["93.184.216.34"]


def _default_mock_robots_fetcher(_robots_url: str) -> tuple[int, str]:
    """Synthetic allow-all robots fetcher for offline mock mode."""
    return 200, "User-agent: *\nAllow: /\n"


def _evaluate_robots_with_fetcher(
    normalized_url: str,
    *,
    strict_robots: bool,
    robots_fetcher: Callable[[str], tuple[int, str]],
    user_agent: str = _DEFAULT_USER_AGENT,
) -> tuple[bool, str | None, str]:
    guard = _load_url_guard()
    parts = urlsplit(normalized_url)
    origin = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
    robots_url = f"{origin}/robots.txt"
    try:
        status, body = robots_fetcher(robots_url)
    except Exception:
        if strict_robots:
            return False, guard.BLOCKED_ROBOTS, "robots_fetch_failed"
        return True, None, "robots_fetch_failed_ignored"

    if status in (404, 410):
        return True, None, "robots_allow_all"
    if 200 <= status < 300:
        rp = RobotFileParser()
        rp.parse((body or "").splitlines())
        if rp.can_fetch(user_agent, normalized_url):
            return True, None, ""
        return False, guard.BLOCKED_ROBOTS, "robots_disallowed"
    if strict_robots:
        return False, guard.BLOCKED_ROBOTS, "robots_fetch_failed"
    return True, None, "robots_fetch_failed_ignored"


def _guard_target_url(
    url: str,
    *,
    is_mock: bool,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
) -> Any:
    """Validate a target URL fail-closed via ``cul_url_guard``."""
    guard = _load_url_guard()
    eff_resolver = resolver if resolver is not None else (_default_mock_resolver if is_mock else None)
    eff_robots = (
        robots_fetcher
        if robots_fetcher is not None
        else (_default_mock_robots_fetcher if is_mock else None)
    )

    if eff_resolver is None:
        return guard.guard_url(
            url,
            strict_robots=strict_robots,
            allow_private=allow_private,
            user_agent=_DEFAULT_USER_AGENT,
            resolver=None,
            robots_fetcher=eff_robots,
        )

    ssrf_res = guard.validate_url(url, allow_private=allow_private, resolver=eff_resolver)
    if not ssrf_res.allowed:
        return ssrf_res

    if strict_robots and eff_robots is not None:
        allowed, reason, detail = _evaluate_robots_with_fetcher(
            ssrf_res.normalized_url,
            strict_robots=strict_robots,
            robots_fetcher=eff_robots,
            user_agent=_DEFAULT_USER_AGENT,
        )
        if not allowed:
            return guard.UrlCheckResult(
                allowed=False,
                url=url,
                normalized_url=ssrf_res.normalized_url,
                reason=reason,
                detail=detail,
                resolved_ips=ssrf_res.resolved_ips,
            )
    elif strict_robots:
        return guard.guard_url(
            url,
            strict_robots=strict_robots,
            allow_private=allow_private,
            user_agent=_DEFAULT_USER_AGENT,
            resolver=eff_resolver,
            robots_fetcher=None,
        )
    return ssrf_res


def _apply_access_block_check(
    capsule: dict[str, Any],
    *,
    http_status: int | None = None,
) -> dict[str, Any]:
    """Run fail-closed CAPTCHA/auth detection on an extracted capsule."""
    guard = _load_url_guard()
    blk = guard.detect_access_block(
        http_status=http_status,
        url=str(capsule.get("final_url") or capsule.get("url") or ""),
        title=str(capsule.get("title") or ""),
        text=" ".join(capsule.get("text_blocks") or []),
    )
    if blk.blocked:
        return _empty_capsule(
            str(capsule.get("url") or ""),
            error=f"{blk.reason}: {blk.detail}",
            elapsed_ms=float(capsule.get("elapsed_ms") or 0.0),
            block_reason=blk.reason,
            final_url=str(capsule.get("final_url") or capsule.get("url") or ""),
        )
    return capsule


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
            if self.in_flight > self.max_in_flight:
                self.max_in_flight = self.in_flight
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


class _HostRateLimiter:
    """Enforces per-host concurrency cap and minimum inter-request spacing."""

    def __init__(
        self,
        *,
        max_per_host: int = MAX_CONCURRENCY_PER_HOST,
        min_interval_ms: float = MIN_HOST_INTERVAL_MS,
    ) -> None:
        self._max_per_host = max(1, int(max_per_host))
        self._min_interval_s = max(0.0, float(min_interval_ms) / 1000.0)
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_start: dict[str, float] = {}

    def semaphore(self, host: str) -> asyncio.Semaphore:
        sem = self._sems.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self._max_per_host)
            self._sems[host] = sem
        return sem

    async def wait_turn(self, host: str) -> None:
        if not host or self._min_interval_s <= 0.0:
            return
        lock = self._locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[host] = lock
        async with lock:
            now = time.monotonic()
            last = self._last_start.get(host)
            if last is not None:
                delay = self._min_interval_s - (now - last)
                if delay > 0.0:
                    await asyncio.sleep(delay)
            self._last_start[host] = time.monotonic()


def load_urls(
    urls: list[str] | None = None,
    urls_file: str | Path | None = None,
) -> list[str]:
    """Load and normalize target URLs from CLI args and/or a JSON file."""
    collected: list[str] = []
    if urls:
        for entry in urls:
            for part in str(entry).split(","):
                cleaned = part.strip()
                if cleaned:
                    collected.append(cleaned)

    if urls_file is not None and str(urls_file).strip():
        path = Path(urls_file)
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict) and isinstance(data.get("urls"), list):
            items = data["urls"]
        else:
            raise ValueError(
                f"Invalid URLs JSON format in {path}: expected list of strings or {{'urls': [...]}}"
            )
        for item in items:
            if not isinstance(item, str):
                raise ValueError(
                    f"Invalid URL entry in {path}: expected string, got {type(item).__name__}"
                )
            cleaned = item.strip()
            if cleaned:
                collected.append(cleaned)

    if not collected:
        raise ValueError("No valid URLs provided via --urls or --urls-file")
    return collected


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
        status_int = http_status if isinstance(http_status, int) and not isinstance(http_status, bool) else None
        return _apply_access_block_check(capsule, http_status=status_int)
    except Exception as exc:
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


def _preflight_urls(
    urls: list[str],
    *,
    is_mock: bool,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
) -> tuple[list[tuple[int, str]], list[dict[str, Any] | None]]:
    """Run ``cul_url_guard`` on every URL before opening any tab or browser."""
    allowed_entries: list[tuple[int, str]] = []
    slots: list[dict[str, Any] | None] = [None] * len(urls)
    for idx, url in enumerate(urls):
        check = _guard_target_url(
            url,
            is_mock=is_mock,
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=resolver,
            robots_fetcher=robots_fetcher,
        )
        if not check.allowed:
            reason = check.reason or "BLOCKED_SSRF"
            detail = check.detail or "blocked"
            slots[idx] = _empty_capsule(
                url,
                error=f"{reason}: {detail}",
                elapsed_ms=0.0,
                block_reason=reason,
                final_url=url,
            )
        else:
            allowed_entries.append((idx, url))
    return allowed_entries, slots


async def _scout_urls_mock(
    urls: list[str],
    *,
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    max_concurrency: int = DEFAULT_MAX_TABS,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    mock_transport: MockScoutCDPTransport | None = None,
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

    clamped_concurrency = _clamp_max_concurrency(max_concurrency)
    transport = mock_transport if mock_transport is not None else MockScoutCDPTransport()
    origins = tuple(dict.fromkeys(_extract_origin(u) for _, u in allowed_entries))
    allowlist = TargetAllowlist(allowed_origins=origins)
    mgr = CDPChannelManager(transport, allowlist)
    global_sem = asyncio.Semaphore(clamped_concurrency)
    host_limiter = _HostRateLimiter()

    async def _run_one(idx: int, url: str) -> dict[str, Any]:
        host = _extract_host(url)
        async with global_sem:
            async with host_limiter.semaphore(host):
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
    max_concurrency: int = DEFAULT_MAX_TABS,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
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

    clamped_concurrency = _clamp_max_concurrency(max_concurrency)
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
                host_limiter = _HostRateLimiter()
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
                    async with global_sem:
                        async with host_limiter.semaphore(host):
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
                            except Exception as exc:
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
                                    except Exception:
                                        pass
                                if lease is not None:
                                    try:
                                        scheduler.release_lease(lease.lease_id)
                                    except Exception:
                                        pass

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


def scout_urls(
    urls: list[str],
    *,
    mode: str = "mock",
    browser_path: str = "",
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    max_concurrency: int = DEFAULT_MAX_TABS,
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
) -> dict[str, Any]:
    """Scout *urls* concurrently over CDP and return structured research capsules."""
    effective_timeout_s = float(per_tab_timeout_s if per_tab_timeout_s is not None else timeout_s)
    clamped_concurrency = _clamp_max_concurrency(max_concurrency)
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
            raise RuntimeError("Python package 'websockets' is required for live CDP research scout")
        capsules = asyncio.run(
            _scout_urls_live(
                urls,
                browser_path=resolved_browser,
                timeout_s=effective_timeout_s,
                max_concurrency=clamped_concurrency,
                farm_wall_clock_s=farm_wall_clock_s,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=resolver,
                robots_fetcher=robots_fetcher,
            )
        )
    else:
        capsules = asyncio.run(
            _scout_urls_mock(
                urls,
                timeout_s=effective_timeout_s,
                max_concurrency=clamped_concurrency,
                farm_wall_clock_s=farm_wall_clock_s,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=resolver,
                robots_fetcher=robots_fetcher,
                mock_transport=mock_transport,
            )
        )

    err_count = sum(1 for c in capsules if c.get("error"))
    ok_count = len(capsules) - err_count
    payload: dict[str, Any] = {
        "tool": "cul_research_scout",
        "mode": effective_mode,
        "honesty_label": "live_verified" if (effective_mode == "live" and ok_count > 0) else "unit_verified",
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Concurrent multi-tab CDP research scout for fractalpus.cul.cdp_channel"
    )
    parser.add_argument(
        "--urls",
        nargs="*",
        default=None,
        help="Target URLs (space- or comma-separated)",
    )
    parser.add_argument(
        "--urls-file",
        default=None,
        help="Path to JSON file containing a list of URLs or {'urls': [...]}",
    )
    parser.add_argument(
        "--mode",
        choices=("mock", "live", "auto"),
        default="mock",
        help="Scout mode: mock (in-memory), live (headless Chromium/Edge), or auto",
    )
    parser.add_argument(
        "--out",
        default="",
        help="Optional path to write formatted JSON output",
    )
    parser.add_argument(
        "--browser-path",
        default="",
        help="Optional explicit path to Chromium/Edge binary for live mode",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_PER_TAB_TIMEOUT_S,
        help=f"Per-command timeout in seconds (default: {DEFAULT_PER_TAB_TIMEOUT_S})",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=DEFAULT_MAX_TABS,
        help=f"Maximum concurrent browser tabs (default: {DEFAULT_MAX_TABS}, hard cap: {HARD_CAP_TABS})",
    )
    parser.add_argument(
        "--strict-robots",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enforce robots.txt fail-closed checks (default: enabled)",
    )
    parser.add_argument(
        "--cache-dir",
        default="",
        help="Optional directory for content-hashed research capsule cache",
    )
    parser.add_argument(
        "--cache-ttl",
        type=float,
        default=DEFAULT_CACHE_TTL_S,
        help=f"Cache TTL in seconds (default: {int(DEFAULT_CACHE_TTL_S)})",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the cache for this run",
    )
    args = parser.parse_args(argv)

    target_urls = load_urls(urls=args.urls, urls_file=args.urls_file)
    payload = scout_urls(
        target_urls,
        mode=args.mode,
        browser_path=args.browser_path,
        timeout_s=args.timeout,
        max_concurrency=args.max_concurrency,
        strict_robots=args.strict_robots,
        cache_dir=args.cache_dir or None,
        cache_ttl_s=args.cache_ttl,
        no_cache=args.no_cache,
    )
    text = json.dumps(payload, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
