"""Cohesive cell package for scripts/ghost_hands_research_scout.py."""

from __future__ import annotations

from .bridges import try_load_web_swarm_orchestrator
from .cache import compute_cache_key, read_cache, write_cache
from .capsule import classify_source_kind, fence_untrusted_web_content, load_urls
from .constants import (
    DEFAULT_BROWSER_SOURCE_RAM_MB,
    DEFAULT_CACHE_TTL_S,
    DEFAULT_CONCURRENCY_BUDGET,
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
    OwnedBrowser,
    PoolScheduler,
    TargetAllowlist,
    WebSocketCDPTransport,
    find_chromium_executable,
)
from .guards import _InlineUrlGuard as _InlineUrlGuard
from .hyper_runner import _run_hyper_parallel_async as _run_hyper_parallel_async
from .orchestrator import scout_sources_hyper_parallel, scout_urls
from .resources import (
    parse_retry_after_seconds,
    probe_host_resources,
    resolve_effective_concurrency,
)
from .transport import MockScoutCDPTransport, find_browser_binary

__all__ = [
    "DEFAULT_BROWSER_SOURCE_RAM_MB",
    "DEFAULT_CACHE_TTL_S",
    "DEFAULT_CONCURRENCY_BUDGET",
    "DEFAULT_FARM_WALL_CLOCK_S",
    "DEFAULT_LIGHTWEIGHT_SOURCE_RAM_MB",
    "DEFAULT_MAX_PER_DOMAIN",
    "DEFAULT_PER_TAB_TIMEOUT_S",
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
    "parse_retry_after_seconds",
    "probe_host_resources",
    "read_cache",
    "resolve_effective_concurrency",
    "scout_sources_hyper_parallel",
    "scout_urls",
    "try_load_web_swarm_orchestrator",
    "write_cache",
]
