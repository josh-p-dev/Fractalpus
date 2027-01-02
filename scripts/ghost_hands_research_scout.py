#!/usr/bin/env python3
"""Concurrent multi-tab CDP research scout for fractalpus.ghost_hands.cdp_channel.

Extracts compact, sanitized JSON research capsules (title, headings, text
blocks, code blocks, links, console errors) across multiple URLs in parallel
without stealing window or cursor focus.

Modes:
- ``mock``: Deterministic in-memory ``MockScoutCDPTransport`` (no browser needed).
- ``http``: Concurrent safe static HTTP fetcher.
- ``live``: Headless Chromium/Edge via ``OwnedBrowser`` +
  ``WebSocketCDPTransport`` + ``CDPChannelManager``, multiplexing flattened
  ``sessionId`` commands over a single browser-level WebSocket.
- ``ghost_hands``: Optional bridge to ``fractalpus.ghost_hands.web_swarm`` with
  graceful fallback to ``mock`` or static HTTP when unavailable.
- ``auto``: Selects the best available transport cleanly.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.research.bitemporal_pyramid import (
    DEFAULT_PYRAMID_PATH,
    refresh_pyramid,
)

_SCRIPTS_DIR = Path(__file__).resolve().parent
if __package__ == "scripts":
    from .ghost_hands_scout_cells import (
        DEFAULT_BROWSER_SOURCE_RAM_MB,
        DEFAULT_CACHE_TTL_S,
        DEFAULT_FARM_WALL_CLOCK_S,
        DEFAULT_LIGHTWEIGHT_SOURCE_RAM_MB,
        DEFAULT_MAX_PER_DOMAIN,
        DEFAULT_PER_TAB_TIMEOUT_S,
        DEFAULT_RAM_HEADROOM_FLOOR_MB,
        DEFAULT_RAM_HEADROOM_FRACTION,
        HYPER_PARALLEL_DEFAULT_SOURCES,
        MAX_BLOCK_CHARS,
        MAX_CONCURRENCY_PER_HOST,
        MAX_PAGE_CHARS,
        MIN_HOST_INTERVAL_MS,
        STATUS_BLOCKED,
        STATUS_ERROR,
        STATUS_HUMAN_HANDOFF_REQUIRED,
        STATUS_OK,
        STATUS_TIMEOUT,
        UNTRUSTED_WEB_CONTENT_END,
        UNTRUSTED_WEB_CONTENT_START,
        WS_MAX_SIZE_BYTES,
        CDPChannelManager,
        MockScoutCDPTransport,
        OwnedBrowser,
        PoolScheduler,
        TargetAllowlist,
        WebSocketCDPTransport,
        classify_source_kind,
        compute_cache_key,
        fence_untrusted_web_content,
        find_browser_binary,
        find_chromium_executable,
        load_urls,
        parse_retry_after_seconds,
        probe_host_resources,
        read_cache,
        resolve_effective_concurrency,
        scout_sources_hyper_parallel,
        scout_urls,
        try_load_web_swarm_orchestrator,
        write_cache,
    )
else:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path = [str(_SCRIPTS_DIR), *sys.path]
    from ghost_hands_scout_cells import (
        DEFAULT_BROWSER_SOURCE_RAM_MB,
        DEFAULT_CACHE_TTL_S,
        DEFAULT_FARM_WALL_CLOCK_S,
        DEFAULT_LIGHTWEIGHT_SOURCE_RAM_MB,
        DEFAULT_MAX_PER_DOMAIN,
        DEFAULT_PER_TAB_TIMEOUT_S,
        DEFAULT_RAM_HEADROOM_FLOOR_MB,
        DEFAULT_RAM_HEADROOM_FRACTION,
        HYPER_PARALLEL_DEFAULT_SOURCES,
        MAX_BLOCK_CHARS,
        MAX_CONCURRENCY_PER_HOST,
        MAX_PAGE_CHARS,
        MIN_HOST_INTERVAL_MS,
        STATUS_BLOCKED,
        STATUS_ERROR,
        STATUS_HUMAN_HANDOFF_REQUIRED,
        STATUS_OK,
        STATUS_TIMEOUT,
        UNTRUSTED_WEB_CONTENT_END,
        UNTRUSTED_WEB_CONTENT_START,
        WS_MAX_SIZE_BYTES,
        CDPChannelManager,
        MockScoutCDPTransport,
        OwnedBrowser,
        PoolScheduler,
        TargetAllowlist,
        WebSocketCDPTransport,
        classify_source_kind,
        compute_cache_key,
        fence_untrusted_web_content,
        find_browser_binary,
        find_chromium_executable,
        load_urls,
        parse_retry_after_seconds,
        probe_host_resources,
        read_cache,
        resolve_effective_concurrency,
        scout_sources_hyper_parallel,
        scout_urls,
        try_load_web_swarm_orchestrator,
        write_cache,
    )

# Explicitly retained at facade level for anti-sandbag invariants (zero invented static caps).
DEFAULT_CONCURRENCY_BUDGET: int | None = None

__all__ = [
    "DEFAULT_BROWSER_SOURCE_RAM_MB",
    "DEFAULT_CACHE_TTL_S",
    "DEFAULT_CONCURRENCY_BUDGET",
    "DEFAULT_FARM_WALL_CLOCK_S",
    "DEFAULT_LIGHTWEIGHT_SOURCE_RAM_MB",
    "DEFAULT_MAX_PER_DOMAIN",
    "DEFAULT_PER_TAB_TIMEOUT_S",
    "DEFAULT_PYRAMID_PATH",
    "DEFAULT_RAM_HEADROOM_FLOOR_MB",
    "DEFAULT_RAM_HEADROOM_FRACTION",
    "HYPER_PARALLEL_DEFAULT_SOURCES",
    "MAX_BLOCK_CHARS",
    "MAX_CONCURRENCY_PER_HOST",
    "MAX_PAGE_CHARS",
    "MIN_HOST_INTERVAL_MS",
    "STATUS_BLOCKED",
    "STATUS_ERROR",
    "STATUS_HUMAN_HANDOFF_REQUIRED",
    "STATUS_OK",
    "STATUS_TIMEOUT",
    "UNTRUSTED_WEB_CONTENT_END",
    "UNTRUSTED_WEB_CONTENT_START",
    "WS_MAX_SIZE_BYTES",
    "CDPChannelManager",
    "MockScoutCDPTransport",
    "OwnedBrowser",
    "PoolScheduler",
    "TargetAllowlist",
    "WebSocketCDPTransport",
    "classify_source_kind",
    "compute_cache_key",
    "fence_untrusted_web_content",
    "find_browser_binary",
    "find_chromium_executable",
    "load_urls",
    "main",
    "parse_retry_after_seconds",
    "probe_host_resources",
    "read_cache",
    "refresh_pyramid",
    "resolve_effective_concurrency",
    "scout_sources_hyper_parallel",
    "scout_urls",
    "try_load_web_swarm_orchestrator",
    "write_cache",
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Concurrent multi-tab CDP research scout for fractalpus.ghost_hands.cdp_channel"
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
        choices=("mock", "http", "live", "ghost_hands", "auto"),
        default="auto",
        help="Scout mode: auto (default), mock, http, live, or ghost_hands",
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
        default=None,
        help=(
            "Maximum concurrent sources (default: live-RAM-adaptive unbounded; "
            "explicit positive integers are honored verbatim)"
        ),
    )
    parser.add_argument(
        "--hyper-parallel",
        action="store_true",
        default=False,
        help="Enable hyper-parallel scouting with live OS RAM/CPU dynamic admission control",
    )
    parser.add_argument(
        "--max-per-domain",
        type=int,
        default=None,
        help=(
            f"Per-domain politeness concurrency limit "
            f"(default: {DEFAULT_MAX_PER_DOMAIN} in hyper-parallel mode; "
            "overridable to any positive int)"
        ),
    )
    parser.add_argument(
        "--unlimited-per-domain",
        action="store_true",
        default=False,
        help="Disable per-domain concurrency limiting (max_per_domain=None)",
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
    parser.add_argument(
        "--refresh-pyramid",
        action="store_true",
        default=False,
        help="Refresh the bi-temporal prior-art pyramid JSONL with scout results",
    )
    parser.add_argument(
        "--pyramid-path",
        default=DEFAULT_PYRAMID_PATH,
        help=f"Path to bi-temporal prior-art pyramid JSONL (default: {DEFAULT_PYRAMID_PATH})",
    )
    args = parser.parse_args(argv)

    target_urls = load_urls(urls=args.urls, urls_file=args.urls_file)
    if args.hyper_parallel or args.mode in ("http", "ghost_hands"):
        eff_max_per_domain: int | None = (
            None
            if args.unlimited_per_domain
            else (
                args.max_per_domain
                if args.max_per_domain is not None
                else DEFAULT_MAX_PER_DOMAIN
            )
        )
        payload: dict[str, Any] = scout_sources_hyper_parallel(
            target_urls,
            mode=args.mode,
            browser_path=args.browser_path,
            timeout_s=args.timeout,
            max_concurrency=args.max_concurrency,
            max_per_domain=eff_max_per_domain,
            strict_robots=args.strict_robots,
            cache_dir=args.cache_dir or None,
            cache_ttl_s=args.cache_ttl,
            no_cache=args.no_cache,
        )
    else:
        eff_max_per_domain = None if args.unlimited_per_domain else args.max_per_domain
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
            hyper_parallel=False,
            max_per_domain=eff_max_per_domain,
        )
    if args.refresh_pyramid:
        pyramid_sources = [
            {
                "url": str(cap.get("final_url") or cap.get("url") or ""),
                "title": str(cap.get("title") or ""),
                "text": "\n".join(
                    [
                        *(str(h) for h in (cap.get("headings") or [])),
                        *(str(tb) for tb in (cap.get("text_blocks") or [])),
                    ]
                ),
                "status": str(
                    cap.get("status") or (STATUS_ERROR if cap.get("error") else STATUS_OK)
                ),
            }
            for cap in (payload.get("capsules") or [])
        ]
        payload["pyramid_refresh"] = refresh_pyramid(
            pyramid_sources,
            pyramid_path=args.pyramid_path,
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
