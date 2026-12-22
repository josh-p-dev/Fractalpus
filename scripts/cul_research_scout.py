#!/usr/bin/env python3
"""Concurrent multi-tab CDP research scout for fractalpus.cul.cdp_channel.

Extracts compact JSON research capsules (title, headings, text blocks, code
blocks, links, console errors) across multiple URLs in parallel without stealing
window or cursor focus.

Modes:
- ``mock``: Deterministic in-memory ``MockScoutCDPTransport`` (no browser needed).
- ``live``: Headless Chromium/Edge via ``--headless=new`` and
  ``--remote-debugging-port=0``, multiplexing flattened ``sessionId`` commands
  over a single browser-level WebSocket.
- ``auto``: Uses ``live`` when a Chromium/Edge binary and ``websockets`` are
  available, otherwise falls back to ``mock``.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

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

_bench = load_sibling_module("cul_cdp_multitab_bench")
find_browser_binary = _bench.find_browser_binary
_websockets_available = _bench._websockets_available
LiveWebSocketCDPTransport = _bench.LiveWebSocketCDPTransport
_extract_ws_url = _bench._extract_ws_url
_terminate_pid = _bench._terminate_pid

_cache = load_sibling_module("cul_scout_cache")
DEFAULT_CACHE_TTL_S = _cache.DEFAULT_CACHE_TTL_S
compute_cache_key = _cache.compute_cache_key
read_cache = _cache.read_cache
write_cache = _cache.write_cache

from fractalpus.cul.cdp_channel import (  # noqa: E402
    CDPChannelManager,
    CDPCommand,
    TargetAllowlist,
)

_CAPSULE_JS = """(() => {
  const headings = Array.from(document.querySelectorAll('h1,h2,h3'))
    .map(el => (el.textContent || '').trim())
    .filter(Boolean)
    .slice(0, 40);
  const text_blocks = Array.from(document.querySelectorAll('p,li,article'))
    .map(el => (el.textContent || '').replace(/\\s+/g, ' ').trim())
    .filter(t => t.length > 0)
    .slice(0, 60);
  const code_blocks = Array.from(document.querySelectorAll('pre,code'))
    .map(el => (el.textContent || '').trim())
    .filter(Boolean)
    .slice(0, 30);
  const links = Array.from(document.querySelectorAll('a[href]'))
    .map(el => ({ text: (el.textContent || '').trim().slice(0, 120), href: el.getAttribute('href') || '' }))
    .filter(l => l.href)
    .slice(0, 50);
  return {
    title: (document.title || '').trim(),
    headings,
    text_blocks,
    code_blocks,
    links,
    console_errors: Array.isArray(window.__culConsoleErrors) ? window.__culConsoleErrors.slice(0, 20) : []
  };
})()"""


def _extract_origin(url: str) -> str:
    """Return ``about:blank`` for ``about:blank``, else ``scheme://netloc``."""
    raw = (url or "").strip()
    if raw.lower() == "about:blank":
        return "about:blank"
    parts = urlsplit(raw)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return raw


def _empty_capsule(url: str, *, error: str | None = None, elapsed_ms: float = 0.0) -> dict[str, Any]:
    return {
        "url": url,
        "title": "",
        "headings": [],
        "text_blocks": [],
        "code_blocks": [],
        "links": [],
        "console_errors": [],
        "elapsed_ms": elapsed_ms,
        "error": error,
    }


def _normalize_capsule(
    url: str,
    raw: dict[str, Any] | None,
    *,
    elapsed_ms: float = 0.0,
    error: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _empty_capsule(url, error=error, elapsed_ms=elapsed_ms)
    return {
        "url": url,
        "title": str(raw.get("title", "")),
        "headings": [str(h) for h in (raw.get("headings") or [])],
        "text_blocks": [str(t) for t in (raw.get("text_blocks") or [])],
        "code_blocks": [str(c) for c in (raw.get("code_blocks") or [])],
        "links": [
            {"text": str(item.get("text", "")), "href": str(item.get("href", ""))}
            for item in (raw.get("links") or [])
            if isinstance(item, dict)
        ],
        "console_errors": [str(e) for e in (raw.get("console_errors") or [])],
        "elapsed_ms": elapsed_ms,
        "error": error,
    }


def _stub_fixture_for_url(url: str) -> dict[str, Any]:
    parts = urlsplit(url)
    host = parts.netloc or url
    path = parts.path or "/"
    return {
        "title": f"Stub: {host}{path}",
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
        self.total_sent = 0
        self._session_urls: dict[str, str] = {}

    def bind_session(self, session_id: str, url: str) -> None:
        """Associate a mock CDP ``session_id`` with a target URL."""
        self._session_urls[session_id] = url

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.in_flight += 1
        self.total_sent += 1
        if self.in_flight > self.max_in_flight:
            self.max_in_flight = self.in_flight
        try:
            if self.delay_s > 0:
                await asyncio.sleep(self.delay_s)
            method = payload.get("method", "")
            params = payload.get("params") or {}
            session_id = str(payload.get("sessionId", ""))
            url = self._session_urls.get(session_id, str(params.get("url", "")))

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
            self.in_flight -= 1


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
                raise ValueError(f"Invalid URL entry in {path}: expected string, got {type(item).__name__}")
            cleaned = item.strip()
            if cleaned:
                collected.append(cleaned)

    if not collected:
        raise ValueError("No valid URLs provided via --urls or --urls-file")
    return collected


_DOM_READY_JS = (
    "(() => ({ readyState: document.readyState || '', href: (location && location.href) || '' }))()"
)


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
        res = await mgr.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _DOM_READY_JS, "returnByValue": True},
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
        await mgr.send_command(session_id, "Runtime.enable", {}, timeout=timeout_s)
        await mgr.send_command(session_id, "Page.navigate", {"url": url}, timeout=timeout_s)
        if not is_mock:
            await _wait_for_dom_ready(mgr, session_id, url, timeout_s=timeout_s)
        eval_res = await mgr.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _CAPSULE_JS, "returnByValue": True},
            timeout=timeout_s,
        )
        raw_val = (
            eval_res.get("result", {}).get("result", {}).get("value")
            if isinstance(eval_res, dict)
            else None
        )
        elapsed_ms = 0.0 if is_mock else round((time.perf_counter() - t0) * 1000.0, 2)
        return _normalize_capsule(url, raw_val if isinstance(raw_val, dict) else None, elapsed_ms=elapsed_ms)
    except Exception as exc:
        elapsed_ms = 0.0 if is_mock else round((time.perf_counter() - t0) * 1000.0, 2)
        return _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)


async def _scout_urls_mock(
    urls: list[str],
    *,
    timeout_s: float = 15.0,
    max_concurrency: int = 8,
    mock_transport: MockScoutCDPTransport | None = None,
) -> list[dict[str, Any]]:
    transport = mock_transport if mock_transport is not None else MockScoutCDPTransport()
    origins = tuple(dict.fromkeys(_extract_origin(u) for u in urls))
    allowlist = TargetAllowlist(allowed_origins=origins)
    mgr = CDPChannelManager(transport, allowlist)
    sem = asyncio.Semaphore(max(1, int(max_concurrency)))

    async def _run_one(idx: int, url: str) -> dict[str, Any]:
        async with sem:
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

    return list(await asyncio.gather(*(_run_one(i, u) for i, u in enumerate(urls))))


async def _scout_urls_live(
    urls: list[str],
    *,
    browser_path: str,
    timeout_s: float = 15.0,
    max_concurrency: int = 8,
) -> list[dict[str, Any]]:
    import websockets

    user_data_dir = tempfile.mkdtemp(prefix="cul_research_scout_")
    cmd = [
        browser_path,
        "--headless=new",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-extensions",
        f"--user-data-dir={user_data_dir}",
        "about:blank",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ws_url = _extract_ws_url(proc, timeout_s=timeout_s)
        async with websockets.connect(ws_url, max_size=None) as ws:
            transport = LiveWebSocketCDPTransport(ws)
            await transport.start()
            origins = tuple(dict.fromkeys(_extract_origin(u) for u in urls))
            allowlist = TargetAllowlist(allowed_origins=origins)
            mgr = CDPChannelManager(transport, allowlist)
            sem = asyncio.Semaphore(max(1, int(max_concurrency)))
            cmd_id_counter = 1_000_000
            cmd_id_lock = asyncio.Lock()

            async def _next_browser_id() -> int:
                nonlocal cmd_id_counter
                async with cmd_id_lock:
                    cmd_id_counter += 1
                    return cmd_id_counter

            async def _run_one(url: str) -> dict[str, Any]:
                async with sem:
                    t0 = time.perf_counter()
                    target_id: str | None = None
                    session_id: str | None = None
                    try:
                        created = await transport.send_browser(
                            await _next_browser_id(),
                            "Target.createTarget",
                            {"url": "about:blank"},
                        )
                        target_id = created["result"]["targetId"]
                        attached = await transport.send_browser(
                            await _next_browser_id(),
                            "Target.attachToTarget",
                            {"targetId": target_id, "flatten": True},
                        )
                        session_id = attached["result"]["sessionId"]
                        origin = _extract_origin(url)
                        mgr.register_tab(target_id, session_id, origin, url=url)
                        return await _scout_single_tab(
                            mgr,
                            session_id,
                            url,
                            timeout_s=timeout_s,
                            is_mock=False,
                        )
                    except Exception as exc:
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        return _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)
                    finally:
                        if session_id is not None:
                            mgr.unregister_tab(session_id)
                        if target_id is not None:
                            try:
                                await transport.send_browser(
                                    await _next_browser_id(),
                                    "Target.closeTarget",
                                    {"targetId": target_id},
                                )
                            except Exception:
                                pass

            try:
                return list(await asyncio.gather(*(_run_one(u) for u in urls)))
            finally:
                await transport.close()
    finally:
        _terminate_pid(proc)
        shutil.rmtree(user_data_dir, ignore_errors=True)


def scout_urls(
    urls: list[str],
    *,
    mode: str = "mock",
    browser_path: str = "",
    timeout_s: float = 15.0,
    max_concurrency: int = 8,
    mock_transport: MockScoutCDPTransport | None = None,
    cache_dir: str | Path | None = None,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    no_cache: bool = False,
) -> dict[str, Any]:
    """Scout *urls* concurrently over CDP and return structured research capsules."""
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
            timeout_s=timeout_s,
            max_concurrency=max_concurrency,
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
                timeout_s=timeout_s,
                max_concurrency=max_concurrency,
            )
        )
    else:
        capsules = asyncio.run(
            _scout_urls_mock(
                urls,
                timeout_s=timeout_s,
                max_concurrency=max_concurrency,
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
        default=15.0,
        help="Per-command timeout in seconds (default: 15.0)",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=8,
        help="Maximum concurrent browser tabs (default: 8)",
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
